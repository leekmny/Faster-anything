"""Exercise the representative entrypoint and prepare an independently applicable file set."""

from difflib import diff_bytes, unified_diff
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from fasteranything.contracts import CandidateArtifact, IntegrityError, verify_files
from fasteranything.contracts.canonical import check_relative, resolve_file
from fasteranything.contracts.models import FileDigest
from fasteranything.core.repair import Failure
from fasteranything.execution import ExecutionService, resolve_workspace_path
from .pipeline import _ok, _same_output
from .workload import CallEvidence, Workload, bind_in_copy


def _go(artifact: CandidateArtifact) -> bool:
    return artifact.provenance is not None and artifact.provenance.target_language == "Go"


def evaluate_entrypoint(workload: Workload, execution: ExecutionService, artifact: CandidateArtifact, *,
                        all_fallback: bool = False) -> tuple[CallEvidence, Failure | None, dict[str, Any]]:
    verify_files(workload.workspace, [artifact.wrapper, artifact.binary])
    attempt = uuid4().hex
    baseline = workload.run(execution, workload.copy(f"baseline-{attempt}"), capture_files=True)
    if baseline.status == "CANCELLED":
        raise InterruptedError("representative workload cancelled")
    if not _ok(baseline):
        return CallEvidence(), "infrastructure_error", {"reason": "ORIGINAL_WORKLOAD_FAILED",
                                                       "status": baseline.status}
    go = _go(artifact)
    tree = workload.copy(f"entrypoint-{attempt}", wrapper=resolve_file(workload.workspace, artifact.wrapper.path),
                         record=True, all_fallback=all_fallback, go_worker=go)
    candidate = workload.run(execution, tree, capture_files=True, delegates_execution=go)
    if candidate.status == "CANCELLED":
        raise InterruptedError("representative workload cancelled")
    verify_files(workload.workspace, [artifact.wrapper, artifact.binary])
    evidence = workload.evidence(tree, artifact.binary.sha256)
    if candidate.status == "TIMEOUT":
        return evidence, "candidate_timeout", {"reason": "WORKLOAD_TIMEOUT", "timeout_ms": workload.timeout_ms}
    if candidate.status != "COMPLETED" or candidate.stdout_truncated or candidate.stderr_truncated:
        return evidence, "infrastructure_error", {"reason": "INCOMPLETE_WORKLOAD_OBSERVATION"}
    if candidate.returncode != 0:
        return evidence, "candidate_crash", {"reason": "WORKLOAD_EXIT", "returncode": candidate.returncode}
    if evidence.reason == "BINARY_HASH_MISMATCH":
        raise IntegrityError("representative entrypoint loaded another binary")
    if evidence.reason is not None:
        return evidence, "dynamic_mismatch", {"reason": evidence.reason}
    if not _same_output(baseline, candidate):
        return evidence, "dynamic_mismatch", {"reason": "PUBLIC_ENTRYPOINT_OUTPUT_OR_FILES_DIFFER"}
    return evidence, None, {}


def _hunk(path: str, original: bytes | None, updated: bytes) -> bytes:
    before = b"/dev/null" if original is None else ("a/" + path).encode()
    after = ("b/" + path).encode()
    if b"\0" in updated or path.endswith((".so", ".pyd", ".dll", ".dylib")):
        return b"Binary files " + before + b" and " + after + b" differ\n"
    lines = diff_bytes(unified_diff, (original or b"").splitlines(keepends=True),
                       updated.splitlines(keepends=True), fromfile=before, tofile=after)
    return b"".join(line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n" for line in lines)


def _runtime_files(artifact: CandidateArtifact) -> list[FileDigest]:
    # Current Rust/C++/Go wrappers resolve the native library beside __file__.
    # Include sibling shared-library dependencies when the backend ships any.
    directory = Path(artifact.binary.path).parent
    files = [artifact.wrapper, artifact.binary]
    for item in artifact.candidate_manifest.files:
        path = Path(item.path)
        if path.parent == directory and item not in files and (
            path.suffix.lower() in {".dll", ".dylib", ".so"} or ".so." in path.name
        ):
            files.append(item)
    return files


def prepare_install(workload: Workload, artifact: CandidateArtifact) -> list[dict[str, Any]]:
    """Publish replacement bytes under the job workspace and leave the user's project intact."""
    cid = check_relative(artifact.candidate_id)
    if "/" in cid:
        raise IntegrityError("candidate ID must be a single component")
    runtime = _runtime_files(artifact)
    verify_files(workload.workspace, runtime)
    source = next((f for f in workload.manifest.snapshot.files if f.path == workload.source_file), None)
    if source is None:
        raise IntegrityError("selected source is absent from the original manifest")
    verify_files(workload.project, [source])
    original = resolve_file(workload.project, source.path).read_bytes()
    if hashlib.sha256(original).hexdigest() != source.sha256:
        raise IntegrityError("source changed while preparing installation")
    final = resolve_workspace_path(workload.workspace, f"patches/{cid}")
    final.parent.mkdir(exist_ok=True, parents=True)
    entries: list[dict[str, Any]] = []
    hunks: list[bytes] = []
    with TemporaryDirectory(prefix=".fa-patch-", dir=final.parent) as temporary:
        stage = Path(temporary) / "bundle"
        project = stage / "project"
        module = project / source.path
        module.parent.mkdir(parents=True)
        module.write_bytes(original)
        install = project / ".fasteranything" / cid
        install.mkdir(parents=True)
        wrapper = install / Path(artifact.wrapper.path).name
        for item in runtime:
            dest = install / Path(item.path).name
            target = dest.relative_to(project).as_posix()
            if resolve_workspace_path(workload.project, target).exists() or dest.exists():
                raise IntegrityError("native installation destination is occupied")
            content = resolve_file(workload.workspace, item.path).read_bytes()
            if hashlib.sha256(content).hexdigest() != item.sha256:
                raise IntegrityError("native installation asset changed")
            dest.write_bytes(content)
            entries.append({"path": target, "before_sha256": None, "replacement": f"patches/{cid}/project/{target}",
                            "after_sha256": item.sha256})
            hunks.append(_hunk(target, None, content))
        bind_in_copy(module, workload.target, wrapper, go_worker=_go(artifact))
        compiled = module.read_bytes()
        hunks.insert(0, _hunk(source.path, original, compiled))
        entries.insert(0, {"path": source.path, "before_sha256": source.sha256,
                          "replacement": f"patches/{cid}/project/{source.path}",
                          "after_sha256": hashlib.sha256(compiled).hexdigest()})
        patch = b"".join(hunks)
        (stage / "changes.patch").write_bytes(patch)
        try:
            stage.rename(final)
        except OSError:
            if not final.is_dir():
                raise
            verify_files(workload.workspace, [FileDigest(path=e["replacement"], sha256=e["after_sha256"])
                                              for e in entries])
            if resolve_file(workload.workspace, f"patches/{cid}/changes.patch").read_bytes() != patch:
                raise IntegrityError("existing installation patch differs") from None
    return entries
