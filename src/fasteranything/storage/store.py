"""Transactional job state. The orchestrator alone owns an active execution lease."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

from fasteranything.contracts.canonical import IntegrityError
from fasteranything.contracts.models import Outcome
from ._files import clean, digest, identifier, local_file, read_object, save_object, try_lease
from ._schema import COLUMNS, columns_for, install


KINDS = tuple(COLUMNS)
STOPPED = {"BLOCKED", "ERROR", "CANCELLED", "INTERRUPTED"}
PASSIVE = STOPPED | {"COMPLETED", "AWAITING_SELECTION", "QUEUED"}
STATES = PASSIVE | {
    "PROFILING",
    "GENERATING",
    "BUILDING",
    "STATIC_CHECKING",
    "DYNAMIC_CHECKING",
    "BENCHMARKING",
    "SELECTING_WINNER",
    "FINAL_CONFIRMATION",
    "REPAIRING",
}


class Store:
    def __init__(self, state_root: Path):
        self.root = Path(state_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = local_file(self.root, "jobs.sqlite3")
        self.owner = uuid4().hex
        self._leases: dict[str, BinaryIO] = {}
        with self.transaction() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS job (
                job_id TEXT PRIMARY KEY, state TEXT NOT NULL, outcome TEXT, spec TEXT NOT NULL,
                checkpoint TEXT NOT NULL, owner TEXT, pid INTEGER, parent_id TEXT REFERENCES job)""")
            con.execute("""CREATE TABLE IF NOT EXISTS event (
                job_id TEXT REFERENCES job, sequence INTEGER, timestamp TEXT NOT NULL,
                event_type TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(job_id,sequence))""")
            install(con)
            con.execute("""CREATE TABLE IF NOT EXISTS apply_record (
                job_id TEXT REFERENCES job, record_id TEXT, candidate_id TEXT NOT NULL,
                status TEXT NOT NULL, receipt_sha256 TEXT NOT NULL, PRIMARY KEY(job_id,record_id))""")
            for row in con.execute("SELECT * FROM job WHERE owner IS NOT NULL").fetchall():
                job = row["job_id"]
                handle = try_lease(self._lease_file(job))
                if handle is not None:
                    with handle:
                        self._release(con, row, crashed=True)
            from .patch import recover_pending

            recover_pending(self, con)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.db, timeout=30, isolation_level=None)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.commit()
        finally:
            con.close()

    def private(self, job_id: str) -> Path:
        return local_file(self.root, "jobs/" + identifier(job_id))

    def workspace(self, job_id: str) -> Path:
        return local_file(self.private(job_id), "workspace")

    def _lease_file(self, job: str) -> Path:
        return local_file(self.private(job), "execution.lock")

    def _row(self, con: sqlite3.Connection, job: str) -> sqlite3.Row:
        row = con.execute("SELECT * FROM job WHERE job_id=?", (identifier(job),)).fetchone()
        if row is None:
            raise KeyError("unknown job")
        return row

    def _guard(self, row: sqlite3.Row) -> None:
        if row["owner"] is not None and row["owner"] != self.owner:
            raise ValueError("job is executing in another client")
        if row["state"] in STOPPED | {"COMPLETED"}:
            raise ValueError("job has already stopped")

    def _event(self, con: sqlite3.Connection, job: str, kind: str, data: dict) -> None:
        stamp = datetime.now(UTC).isoformat()
        ref = save_object(self.private(job), clean(data))
        con.execute(
            """INSERT INTO event SELECT ?, COALESCE(MAX(sequence),0)+1, ?, ?, ?
                       FROM event WHERE job_id=?""",
            (job, stamp, identifier(kind), ref, job),
        )

    def _snapshot(self, row: sqlite3.Row) -> dict:
        home = self.private(row["job_id"])
        return {
            "job_id": row["job_id"],
            "state": row["state"],
            "outcome": row["outcome"],
            "spec": read_object(home, row["spec"]),
            "checkpoint": read_object(home, row["checkpoint"]),
        }

    def get(self, job_id: str) -> dict:
        with self.transaction() as con:
            return self._snapshot(self._row(con, job_id))

    def state(self, job_id: str) -> str:
        con = sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True, timeout=30)
        try:
            row = con.execute(
                "SELECT state FROM job WHERE job_id=?", (identifier(job_id),)
            ).fetchone()
            if row is None:
                raise KeyError("unknown job")
            return row[0]
        finally:
            con.close()

    def create(
        self, spec: dict, job_id: str | None = None, *, parent_id: str | None = None
    ) -> dict:
        job = identifier(job_id or uuid4().hex)
        data = clean(spec, spec=True)
        if spec.get("env"):
            from fasteranything.execution.service import effective_environment

            effective_environment(spec["env"])
        home = self.private(job)
        with self.transaction() as con:
            if con.execute("SELECT 1 FROM job WHERE job_id=?", (job,)).fetchone():
                raise ValueError("duplicate job")
            self.workspace(job).mkdir(parents=True, mode=0o700, exist_ok=False)
            con.execute(
                "INSERT INTO job VALUES (?,?,?,?,?,NULL,NULL,?)",
                (job, "QUEUED", None, save_object(home, data), save_object(home, {}), parent_id),
            )
            self._event(con, job, "state", {"state": "QUEUED"})
            return self._snapshot(self._row(con, job))

    def clone(self, job_id: str, overrides: dict) -> dict:
        return self.create({**self.get(job_id)["spec"], **overrides}, parent_id=job_id)

    def begin(self, job_id: str, *, resume: bool = False) -> None:
        with self.transaction() as con:
            row = self._row(con, job_id)
            allowed = STOPPED if resume else {"QUEUED", "AWAITING_SELECTION"}
            if row["owner"] is not None or row["state"] not in allowed:
                raise ValueError("job cannot start in its current state")
            handle = try_lease(self._lease_file(job_id))
            if handle is None:
                raise ValueError("execution lease is already held")
            try:
                con.execute(
                    """UPDATE job SET owner=?,pid=?,state=?,outcome=NULL WHERE job_id=?""",
                    (self.owner, os.getpid(), "QUEUED" if resume else row["state"], job_id),
                )
                self._event(con, job_id, "resumed" if resume else "started", {})
                con.commit()
            except BaseException:
                handle.close()
                raise
            self._leases[job_id] = handle

    def _release(self, con: sqlite3.Connection, row: sqlite3.Row, *, crashed: bool) -> None:
        job = row["job_id"]
        if row["state"] not in PASSIVE or (crashed and row["state"] == "QUEUED"):
            con.execute(
                "UPDATE job SET state='INTERRUPTED',outcome='INTERRUPTED' WHERE job_id=?", (job,)
            )
            self._event(con, job, "state", {"state": "INTERRUPTED"})
        con.execute("UPDATE job SET owner=NULL,pid=NULL WHERE job_id=?", (job,))

    def end(self, job_id: str) -> None:
        with self.transaction() as con:
            row = self._row(con, job_id)
            if row["owner"] != self.owner:
                raise ValueError("execution lease is not owned by this client")
            self._release(con, row, crashed=False)
            con.commit()
            self._leases.pop(job_id).close()

    def cancel(self, job_id: str) -> dict:
        with self.transaction() as con:
            row = self._row(con, job_id)
            if row["state"] not in STOPPED | {"COMPLETED"}:
                con.execute(
                    "UPDATE job SET state='CANCELLED',outcome='CANCELLED' WHERE job_id=?", (job_id,)
                )
                self._event(con, job_id, "state", {"state": "CANCELLED"})
            return self._snapshot(self._row(con, job_id))

    def transition(
        self, job_id: str, state: str, *, outcome: str | None = None, checkpoint: dict | None = None
    ) -> dict:
        if state not in STATES or (outcome is not None and outcome not in set(Outcome)):
            raise ValueError("unknown job state or outcome")
        if state in STOPPED:
            if outcome is not None and outcome != state:
                raise ValueError("invalid stopped outcome")
            outcome = state
        elif (state == "COMPLETED") != (outcome is not None) or outcome in STOPPED:
            raise ValueError("invalid outcome for execution state")
        with self.transaction() as con:
            row = self._row(con, job_id)
            self._guard(row)
            return self._transition(con, row, state, outcome, checkpoint)

    def _transition(self, con, row, state, outcome, checkpoint) -> dict:
        job = row["job_id"]
        cp = (
            row["checkpoint"]
            if checkpoint is None
            else save_object(self.private(job), clean(checkpoint))
        )
        con.execute(
            "UPDATE job SET state=?,outcome=?,checkpoint=? WHERE job_id=?",
            (state, outcome, cp, job),
        )
        self._event(con, job, "state", {"state": state, "outcome": outcome})
        return self._snapshot(self._row(con, job))

    def finish(self, job_id: str, decision: dict, checkpoint: dict) -> dict:
        outcome = Outcome(decision["outcome"]).value
        state = outcome if outcome in STOPPED else "COMPLETED"
        with self.transaction() as con:
            row = self._row(con, job_id)
            self._guard(row)
            if state == "COMPLETED":
                self._record(con, job_id, "decision", "final", decision)
            else:
                self._event(con, job_id, "stop", decision)
            return self._transition(con, row, state, outcome, checkpoint)

    def checkpoint(self, job_id: str, data: dict) -> None:
        with self.transaction() as con:
            self._guard(self._row(con, job_id))
            ref = save_object(self.private(job_id), clean(data))
            con.execute("UPDATE job SET checkpoint=? WHERE job_id=?", (ref, job_id))

    def event(self, job_id: str, event_type: str, payload: dict) -> None:
        with self.transaction() as con:
            self._row(con, job_id)
            self._event(con, job_id, event_type, payload)

    def events(self, job_id: str, after_sequence: int = 0) -> list[dict]:
        if after_sequence < 0:
            raise ValueError("invalid sequence cursor")
        with self.transaction() as con:
            self._row(con, job_id)
            rows = con.execute(
                "SELECT * FROM event WHERE job_id=? AND sequence>? ORDER BY sequence",
                (job_id, after_sequence),
            )
            return [
                {**dict(row), "payload": read_object(self.private(job_id), row["payload"])}
                for row in rows
            ]

    def record(
        self, job_id: str, kind: str, key: str, payload: dict, *, checkpoint: dict | None = None
    ) -> None:
        with self.transaction() as con:
            self._guard(self._row(con, job_id))
            self._record(con, job_id, kind, key, payload)
            if checkpoint is not None:
                ref = save_object(self.private(job_id), clean(checkpoint))
                con.execute("UPDATE job SET checkpoint=? WHERE job_id=?", (ref, job_id))

    def _record(self, con, job_id: str, kind: str, key: str, payload: dict) -> None:
        if kind not in KINDS:
            raise ValueError("unknown record type")
        identifier(key)
        if kind in {"static_result", "dynamic_result", "benchmark"}:
            from .evidence import bind_files

            payload = bind_files(self.workspace(job_id), payload)
        cid = payload.get("candidate_id") or payload.get("request", {}).get("candidate_id")
        if cid is not None:
            identifier(cid)
        signed = kind in {
            "static_result",
            "dynamic_result",
            "benchmark",
            "candidate",
            "build",
            "source_snapshot",
        }
        ref = save_object(self.private(job_id), clean(payload, spec=signed))
        previous = con.execute(
            f"SELECT receipt_sha256 FROM {kind} WHERE job_id=? AND record_id=?", (job_id, key)
        ).fetchone()
        if previous:
            if previous[0] != ref:
                raise IntegrityError("cannot replace recorded evidence")
            return
        columns = columns_for(kind, payload)
        con.execute(
            f"INSERT INTO {kind} (job_id,record_id,candidate_id,receipt_sha256,{','.join(columns)}) "
            f"VALUES(?,?,?,?,{','.join('?' for _ in columns)})",
            (job_id, key, cid, ref, *columns.values()),
        )

    def _records(self, con: sqlite3.Connection, job: str, kind: str) -> dict[str, Any]:
        if kind not in KINDS:
            raise ValueError("unknown record type")
        rows = con.execute(f"SELECT * FROM {kind} WHERE job_id=? ORDER BY rowid", (job,))
        data = {}
        for row in rows:
            receipt = read_object(self.private(job), row["receipt_sha256"])
            candidate = receipt.get("candidate_id") or receipt.get("request", {}).get(
                "candidate_id"
            )
            if row["candidate_id"] != candidate or any(
                row[k] != v for k, v in columns_for(kind, receipt).items()
            ):
                raise IntegrityError("SQLite evidence differs from its immutable receipt")
            data[row["record_id"]] = receipt
        return data

    def records(self, job_id: str, kind: str) -> list[dict]:
        with self.transaction() as con:
            self._row(con, job_id)
            return list(self._records(con, job_id, kind).values())

    def export(self, job_id: str, format: str = "public") -> dict:
        from .evidence import export

        return export(self, job_id, format)

    def prepare_patch(self, job_id: str, candidate_id: str, entries: list[dict]) -> None:
        from .patch import validate_entries

        root = self.workspace(job_id)
        validate_entries(root, entries)
        patch: dict = {"candidate_id": candidate_id, "entries": entries}
        rel = f"patches/{identifier(candidate_id)}/changes.patch"
        file = local_file(root, rel)
        if file.is_file():
            patch["patch_file"] = {"path": rel, "sha256": digest(file.read_bytes())}
        self.record(job_id, "patch", candidate_id, patch)

    def apply(self, job_id: str, candidate_id: str, project: Path, dry_run: bool = False) -> dict:
        from .patch import apply

        return apply(self, job_id, candidate_id, project, dry_run)

    def rollback(self, job_id: str, apply_record_id: str, project: Path) -> dict:
        from .patch import rollback

        return rollback(self, job_id, apply_record_id, project)

    def list(self) -> list[dict]:
        with self.transaction() as con:
            return [self._snapshot(row) for row in con.execute("SELECT * FROM job ORDER BY rowid")]
