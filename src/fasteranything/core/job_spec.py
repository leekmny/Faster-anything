"""Optimization options and the immutable workload inputs supplied to team modules."""

from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from fasteranything.contracts import ProjectManifest, SourceSnapshot
from fasteranything.contracts.models import FileDigest
from fasteranything.profiling.project import ProfileSpec, command_for, inventory
from fasteranything.storage._files import digest, encode, write_atomic
from .repair import Policy


class JobSpec(ProfileSpec):
    fixture: bool = False
    fixture_case: str = "improved"
    languages: list[Literal["Rust", "Go", "C++", "rust", "go", "cpp"]] | None = Field(
        default=None, min_length=1)
    policy: Policy = Field(default_factory=Policy)
    module_transport: Literal["cli", "python"] = "cli"
    model: str | None = None
    confirmation_argv: list[str] | None = Field(default=None, min_length=2)

    def profile_spec(self) -> dict[str, Any]:
        return self.model_dump(mode="json", include=set(ProfileSpec.model_fields))


def publish(root: Path, path: str, data: Any) -> FileDigest:
    raw = encode(data)
    write_atomic(root / path, raw)
    return FileDigest(path=path, sha256=digest(raw))


def stage_experiment(root: Path, spec: JobSpec, analysis: dict, selection: list[str],
                     policy: Policy) -> tuple[SourceSnapshot, FileDigest]:
    """Relocate the original project once. Every checker can verify the same files."""
    original = spec.project_path.resolve(strict=True)
    if root.is_relative_to(original):
        raise ValueError("job storage must be outside the source project")
    manifest = ProjectManifest.model_validate(analysis["project_manifest"])
    stage = root / "source"
    expected = {f.path: f.sha256 for f in (*manifest.snapshot.files, *manifest.resources)}
    if not stage.exists():
        # A crash cannot publish a half-copied snapshot to the next run.
        from tempfile import TemporaryDirectory
        with TemporaryDirectory(dir=root) as scratch:
            copied = Path(scratch) / "project"
            if inventory(original, copied) != expected:
                raise ValueError("project changed while staging the experiment")
            copied.rename(stage)
    if inventory(stage) != expected:
        raise ValueError("staged experiment no longer matches the source snapshot")
    snapshot = manifest.staged_snapshot("source")
    holdout = None
    if spec.confirmation_argv:
        registered = command_for(spec.model_copy(update={"argv": spec.confirmation_argv}), original)
        if (registered.argv, registered.absolute_indices) == (manifest.argv, manifest.absolute_argv_indices):
            raise ValueError("selection and confirmation commands must use independent workloads")
        holdout = {"argv": registered.argv, "absolute_argv_indices": registered.absolute_indices}
    experiment = {
        "project_root": "source", "snapshot_includes_resources": True, "cwd": manifest.cwd, "selection": {
            "argv": manifest.argv, "absolute_argv_indices": manifest.absolute_argv_indices},
        "confirmation": holdout, "confirmation_source": "registered" if holdout else "module_prepared",
        "project_manifest": manifest.model_dump(mode="json"), "targets": selection,
        "workload_sha256": analysis["profile"]["workload_sha256"], "stdin": spec.stdin,
        "environment": spec.env, "objective": "workload_median_ns", "tie_break": "candidate_id",
        "threshold": policy.threshold,
    }
    return snapshot, publish(root, "experiment.json", experiment)
