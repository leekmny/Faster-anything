"""Explicit project mutation with preimage checks, durable backups and recovery."""

import errno
import os
import re
import sqlite3
import stat
from pathlib import Path
from uuid import uuid4

from fasteranything.contracts.canonical import check_relative, load_strict_json
from ._files import digest, encode, identifier, local_file, read_object, save_object, write_atomic
from .evidence import Evidence, require
from .store import Store


def _sha(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def validate_entries(workspace: Path, entries: list[dict]) -> None:
    require(bool(entries), "empty installation patch")
    destinations: set[str] = set()
    for e in entries:
        path = check_relative(e["path"]).casefold()
        require(
            path not in destinations and ".git" not in path.split("/"), "unsafe patch destination"
        )
        require(
            all(
                not (path.startswith(other + "/") or other.startswith(path + "/"))
                for other in destinations
            ),
            "overlapping patch destinations",
        )
        destinations.add(path)
        require(e["before_sha256"] is None or _sha(e["before_sha256"]), "invalid original digest")
        replacement = local_file(workspace, e["replacement"])
        require(
            _sha(e["after_sha256"])
            and replacement.is_file()
            and digest(replacement.read_bytes()) == e["after_sha256"],
            "patch replacement digest changed",
        )


def _project(store: Store, con: sqlite3.Connection, job: str, supplied: Path) -> Path:
    path = Path(supplied).resolve(strict=True)
    spec = store._snapshot(store._row(con, job))["spec"]
    configured = spec.get("project_path")
    require(
        configured and path == Path(configured).resolve(strict=True),
        "patch targets a different project",
    )
    require(
        path.is_dir()
        and not path.is_relative_to(store.root / "jobs")
        and not store.root.is_relative_to(path),
        "job storage must be separate from the project",
    )
    return path


def _current(file: Path) -> str | None:
    if not file.exists():
        return None
    require(file.is_file(), "patch destination is not a regular file")
    return digest(file.read_bytes())


def _backup(home: Path, raw: bytes) -> str:
    sha = digest(raw)
    file = local_file(home, "backup/" + sha)
    if not file.exists():
        write_atomic(file, raw)
    require(digest(file.read_bytes()) == sha, "backup is damaged")
    return sha


def _restore_file(home: Path, project: Path, entry: dict, side: str) -> None:
    path = local_file(project, entry["path"])
    expected = entry[side + "_sha256"]
    if expected is None:
        path.unlink()
        return
    data = local_file(home, "backup/" + expected).read_bytes()
    require(digest(data) == expected, "backup digest changed")
    write_atomic(path, data, entry[side + "_mode"])


def _write_group(
    home: Path, project: Path, entries: list[dict], *, to: str, recovery: bool
) -> None:
    previous = "after" if to == "before" else "before"
    pending = []
    conflict = False
    # Publish dependencies before enabling the module. Restore the module before removing them.
    ordered = sorted(entries, key=lambda e: e["before_sha256"] is not None, reverse=to == "before")
    for entry in ordered:
        actual = _current(local_file(project, entry["path"]))
        if recovery and actual == entry[to + "_sha256"]:
            continue
        if recovery and actual != entry[previous + "_sha256"]:
            conflict = True
            continue
        require(actual == entry[previous + "_sha256"], "project edit conflict")
        pending.append(entry)
    for entry in pending:
        require(
            _current(local_file(project, entry["path"])) == entry[previous + "_sha256"],
            "project edit conflict",
        )
        _restore_file(home, project, entry, to)
    require(not conflict, "project edit conflict during recovery")


def _remove_empty_dirs(project: Path, directories: list[str]) -> None:
    for name in sorted(directories, key=lambda d: d.count("/"), reverse=True):
        folder = local_file(project, name)
        try:
            folder.rmdir()
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                raise


def _journal(home: Path, record_id: str) -> Path:
    return local_file(home, "pending/" + identifier(record_id) + ".json")


def _commit_files(
    store: Store,
    con: sqlite3.Connection,
    job: str,
    rid: str,
    receipt: dict,
    project: Path,
    *,
    rollback: bool,
) -> None:
    home = store.private(job)
    ref = save_object(home, receipt)
    pending = _journal(home, rid)
    require(not pending.exists(), "unfinished project mutation")
    journal = encode({"receipt": ref, "rollback": rollback})
    write_atomic(pending, journal)
    new_side = "before" if rollback else "after"
    try:
        _write_group(home, project, receipt["entries"], to=new_side, recovery=False)
        if rollback:
            _remove_empty_dirs(project, receipt["created_dirs"])
        status = "ROLLED_BACK" if rollback else "APPLIED"
        if rollback:
            con.execute(
                "UPDATE apply_record SET status=? WHERE job_id=? AND record_id=?",
                (status, job, rid),
            )
        else:
            con.execute(
                "INSERT INTO apply_record VALUES(?,?,?,?,?)",
                (job, rid, receipt["candidate_id"], status, ref),
            )
        store._event(con, job, "rollback" if rollback else "apply", {"apply_record_id": rid})
        con.commit()
    except BaseException:
        con.rollback()
        # Reacquire the writer lock if an error occurred while committing.
        con.execute("BEGIN IMMEDIATE")
        _recover_one(store, con, job, pending)
        raise
    con.execute("BEGIN IMMEDIATE")
    if pending.exists() and pending.read_bytes() == journal:
        pending.unlink()


def _recover_one(store: Store, con: sqlite3.Connection, job: str, pending: Path) -> None:
    if not pending.exists():
        return
    home = store.private(job)
    info = load_strict_json(local_file(home, pending.relative_to(home).as_posix()).read_bytes())
    receipt = read_object(home, info["receipt"])
    project = _project(store, con, job, Path(receipt["project"]))
    require(_identity(project) == receipt["project_identity"], "project directory identity changed")
    row = con.execute(
        "SELECT status FROM apply_record WHERE job_id=? AND record_id=?", (job, pending.stem)
    ).fetchone()
    completed = "ROLLED_BACK" if info["rollback"] else "APPLIED"
    if row is None or row[0] != completed:
        _write_group(
            home,
            project,
            receipt["entries"],
            to="after" if info["rollback"] else "before",
            recovery=True,
        )
        if not info["rollback"]:
            _remove_empty_dirs(project, receipt["created_dirs"])
    pending.unlink(missing_ok=True)


def recover_pending(store: Store, con: sqlite3.Connection) -> None:
    for row in con.execute("SELECT job_id FROM job"):
        job = row["job_id"]
        folder = local_file(store.private(job), "pending")
        for pending in folder.glob("*.json"):
            try:
                _recover_one(store, con, job, pending)
            except (ValueError, OSError):
                # Preserve both user edits and the recovery journal. Unrelated jobs remain usable.
                continue


def _identity(path: Path) -> str:
    s = os.stat(path)
    return digest(encode([str(path), s.st_dev, s.st_ino]))


def _check_pending(home: Path) -> None:
    require(not any(local_file(home, "pending").glob("*.json")), "pending recovery conflict")


def apply(store: Store, job: str, candidate_id: str, project: Path, dry_run: bool) -> dict:
    with store.transaction() as con:
        home = store.private(job)
        _check_pending(home)
        project = _project(store, con, job, project)
        proof = Evidence(store, con, job)
        proof.verify()
        decision = proof.decision
        require(
            proof.row["state"] == "COMPLETED"
            and proof.row["outcome"] == "IMPROVED"
            and decision.get("candidate_id") == candidate_id
            and not proof.fixture
            and not decision.get("fixture"),
            "installation requires a confirmed live winner",
        )
        patch = proof.records["patch"].get(candidate_id)
        require(patch and patch["candidate_id"] == candidate_id, "missing candidate patch")
        assert patch is not None
        entries = patch["entries"]
        validate_entries(proof.root, entries)
        candidate = proof.candidates[candidate_id]
        after = {e["after_sha256"] for e in entries}
        require(
            {candidate.binary.sha256, candidate.wrapper.sha256} <= after,
            "patch does not install frozen artifact",
        )
        sources = [f for s in proof.records["source_snapshot"].values() for f in s["files"]]
        installed = []
        created_dirs = set()
        for e in entries:
            dst = local_file(project, e["path"])
            original = _current(dst)
            require(original == e["before_sha256"], "original project changed")
            if original is not None:
                require(
                    any(
                        f["sha256"] == original
                        and (f["path"] == e["path"] or f["path"].endswith("/" + e["path"]))
                        for f in sources
                    ),
                    "patch lacks analyzed preimage",
                )
                if candidate.provenance:
                    require(
                        original == candidate.provenance.source.sha256,
                        "patch edits a file outside the selected target",
                    )
            else:
                require(
                    any(f.sha256 == e["after_sha256"] for f in candidate.candidate_manifest.files),
                    "new file was not part of the frozen build",
                )
            if not dry_run:
                folder = dst.parent
                while folder != project and not folder.exists():
                    created_dirs.add(folder.relative_to(project).as_posix())
                    folder = folder.parent
                replacement = local_file(proof.root, e["replacement"])
                require(
                    _backup(home, replacement.read_bytes()) == e["after_sha256"],
                    "replacement changed",
                )
                mode = None
                if original is not None:
                    require(_backup(home, dst.read_bytes()) == original, "original project changed")
                    mode = stat.S_IMODE(dst.stat().st_mode)
                installed.append(
                    {
                        **e,
                        "before_mode": mode,
                        "after_mode": mode
                        if mode is not None
                        else stat.S_IMODE(replacement.stat().st_mode),
                    }
                )
        rid = None
        if not dry_run:
            rid = uuid4().hex
            receipt = {
                "candidate_id": candidate_id,
                "project": str(project),
                "project_identity": _identity(project),
                "entries": installed,
                "created_dirs": sorted(created_dirs),
            }
            _commit_files(store, con, job, rid, receipt, project, rollback=False)
        return {
            "job_id": job,
            "candidate_id": candidate_id,
            "dry_run": dry_run,
            "apply_record_id": rid,
            "changed_files": [e["path"] for e in entries],
        }


def rollback(store: Store, job: str, rid: str, project: Path) -> dict:
    with store.transaction() as con:
        home = store.private(job)
        _check_pending(home)
        project = _project(store, con, job, project)
        row = con.execute(
            "SELECT * FROM apply_record WHERE job_id=? AND record_id=?", (job, identifier(rid))
        ).fetchone()
        require(row is not None and row["status"] == "APPLIED", "no active installation record")
        receipt = read_object(home, row["receipt_sha256"])
        require(
            _identity(project) == receipt["project_identity"], "project directory identity changed"
        )
        for entry in receipt["entries"]:
            require(
                _current(local_file(project, entry["path"])) == entry["after_sha256"],
                "project edit conflict",
            )
        _commit_files(store, con, job, rid, receipt, project, rollback=True)
        return {
            "job_id": job,
            "apply_record_id": rid,
            "changed_files": [e["path"] for e in receipt["entries"]],
        }
