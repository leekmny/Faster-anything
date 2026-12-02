"""Shared candidate identity, immutable build receipts and guarded dispatch."""
import hashlib
import re
import shutil
import sys
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from fasteranything.contracts.canonical import IntegrityError, canonical_bytes, load_strict_json, resolve_file
from fasteranything.contracts.envelopes import verify_files
from fasteranything.contracts.models import BuildProvenance, BuildResult, CandidateArtifact, FileDigest, SourceSnapshot
from fasteranything.execution.paths import resolve_workspace_path
from fasteranything.execution.service import ExecutionService

from .signature import RustSignature

Language = Literal["Rust", "Go", "C++"]


def _digest(path: str, content: bytes) -> FileDigest:
    return FileDigest(path=path, sha256=hashlib.sha256(content).hexdigest())


@dataclass(frozen=True)
class PreparedCandidate:
    candidate_id: str
    module_name: str
    source: FileDigest
    signature: RustSignature
    model: str
    prompt_version: str
    fixture: bool
    template_sha256: str
    files: tuple[FileDigest, ...]


class ArtifactBackend(ABC):
    language: Language
    prefix: str

    def __init__(
        self, workspace: Path, execution: ExecutionService, *, python: str | Path = sys.executable,
    ):
        self.workspace = workspace.resolve(strict=True)
        self.execution = execution
        self.python = str(python)

    def _root(self, candidate_id: str) -> Path:
        if not re.fullmatch(rf"{self.prefix}_[0-9a-f]{{32}}", candidate_id):
            raise IntegrityError("invalid native candidate ID")
        root = self.workspace / "candidates" / candidate_id
        if root != resolve_workspace_path(self.workspace, self._relative(root)):
            raise IntegrityError("unexpected native candidate directory")
        return root

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.workspace).as_posix()

    def build(
        self, prepared: PreparedCandidate, *, cancel_token: str | None = None,
    ) -> BuildResult:
        # The service's OS lock survives neither a crash nor a killed supervisor.
        # Hold it through publication so a retry can safely reclaim an incomplete build.
        with self.execution.acquire_exclusive_benchmark_slot(prepared.candidate_id):
            return self._build_locked(prepared, cancel_token)

    @abstractmethod
    def _build_locked(self, prepared: PreparedCandidate, cancel_token: str | None) -> BuildResult: ...

    def _publish_artifact(
        self, prepared: PreparedCandidate, *, stage: Path, final: Path, binary_name: str,
        binary_data: bytes, wrapper_template: str, generated_source: FileDigest,
        lockfile: FileDigest, versions: dict[str, str], options: list[str],
        extras: tuple[tuple[str, bytes], ...] = (),
    ) -> BuildResult:
        stage.mkdir()

        def save(name: str, content: bytes) -> FileDigest:
            file = stage / name
            with file.open("xb") as stream:
                stream.write(content)
            return _digest(self._relative(final / name), content)

        binary = save(binary_name, binary_data)
        extra_files = [save(name, data) for name, data in extras]
        wrapper_text = (wrapper_template.replace("FA_MODULE", repr(prepared.module_name))
                        .replace("FA_BINARY", repr(binary_name)).replace("FA_SHA256", repr(binary.sha256))
                        .replace("FA_PARAMETERS", repr([asdict(p) for p in prepared.signature.parameters]))
                        .replace("FA_RETURNS", repr(prepared.signature.returns)))
        wrapper = save("wrapper.py", wrapper_text.encode())
        provenance = BuildProvenance(
            source=prepared.source, target=prepared.signature.target, target_language=self.language,
            model=prepared.model, prompt_version=prepared.prompt_version, fixture=prepared.fixture,
            module_name=prepared.module_name, template_sha256=prepared.template_sha256,
            generated_source=generated_source, lockfile=lockfile,
            semantic_contract_sha256=prepared.signature.contract_sha256,
            toolchain=versions, build_options=options,
        )
        artifacts = [*prepared.files, *extra_files, binary, wrapper]
        result = BuildResult(candidate_id=prepared.candidate_id, status="BUILT", exit_code=0,
                             provenance=provenance, artifacts=artifacts, diagnostics=[])
        build = save("build.json", canonical_bytes(result.model_dump(mode="json")))
        artifact = CandidateArtifact(
            candidate_id=prepared.candidate_id, wrapper=wrapper, build=build, binary=binary,
            provenance=provenance, candidate_manifest=SourceSnapshot(files=[*artifacts, build]),
        )
        save("artifact.json", canonical_bytes(artifact.model_dump(mode="json")))
        stage.rename(final)
        return result

    def _read_build(self, artifact: CandidateArtifact) -> BuildResult:
        path = resolve_file(self.workspace, artifact.build.path)
        return BuildResult.model_validate(load_strict_json(path.read_bytes()))

    def _verified(self, candidate_id: str) -> CandidateArtifact:
        root = self._root(candidate_id)
        path = root / "artifact" / "artifact.json"
        if not path.exists():
            raise FileNotFoundError("candidate has no published build")
        path = resolve_file(self.workspace, self._relative(path))
        artifact = CandidateArtifact.model_validate(load_strict_json(path.read_bytes()))
        provenance = artifact.provenance
        if not provenance or provenance.target_language != self.language or artifact.candidate_id != candidate_id:
            raise IntegrityError("artifact candidate binding mismatch")
        if not all(
            Path(f.path).is_relative_to(self._relative(root)) for f in artifact.candidate_manifest.files
        ):
            raise IntegrityError("artifact contains files from another candidate")
        verify_files(self.workspace, [*artifact.candidate_manifest.files, artifact.build,
                                      artifact.wrapper, artifact.binary, provenance.source])
        build = self._read_build(artifact)
        if (
            build.candidate_id != candidate_id or build.provenance != provenance
            or build.status != "BUILT" or build.exit_code != 0
            or [*build.artifacts, artifact.build] != artifact.candidate_manifest.files
            or any(f not in build.artifacts for f in (
                artifact.wrapper, artifact.binary, provenance.generated_source, provenance.lockfile,
            ))
        ):
            raise IntegrityError("build receipt does not match the candidate")
        return artifact

    def describe_artifact(self, prepared: PreparedCandidate) -> CandidateArtifact:
        artifact = self._verified(prepared.candidate_id)
        provenance = artifact.provenance
        if (
            provenance is None or provenance.module_name != prepared.module_name
            or provenance.source != prepared.source or provenance.template_sha256 != prepared.template_sha256
            or provenance.semantic_contract_sha256 != prepared.signature.contract_sha256
            or provenance.target != prepared.signature.target or provenance.model != prepared.model
            or provenance.prompt_version != prepared.prompt_version or provenance.fixture != prepared.fixture
            or any(f not in artifact.candidate_manifest.files for f in prepared.files)
        ):
            raise IntegrityError("artifact differs from prepared candidate")
        return artifact

    def create_invocation(self, artifact: CandidateArtifact) -> str:
        if self._verified(artifact.candidate_id) != artifact:
            raise IntegrityError("invocation does not match the recorded candidate")
        return artifact.wrapper.path

    def _discard_intermediates(self, path: Path) -> None:
        if (path != resolve_workspace_path(self.workspace, self._relative(path))
                or path.is_symlink() or path.is_junction()):
            raise IntegrityError("unexpected native build scratch directory")
        if path.exists():
            shutil.rmtree(path)

    def cleanup(self, prepared: PreparedCandidate) -> None:
        root = self._root(prepared.candidate_id)
        with self.execution.acquire_exclusive_benchmark_slot(prepared.candidate_id):
            self._discard_intermediates(root / ".building")
