"""Build one immutable PyO3 extension per candidate with the common execution service."""

import base64
import csv
import hashlib
import io
import re
import shutil
import sys
import uuid
import zipfile
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Literal

from fasteranything.contracts.canonical import (
    IntegrityError, canonical_bytes, compute_request_sha256, load_strict_json, resolve_file,
)
from fasteranything.contracts.envelopes import verify_files
from fasteranything.contracts.execution_models import ExecutionRequest, ExecutionResult
from fasteranything.contracts.models import (
    BuildProvenance, BuildResult, CandidateArtifact, FileDigest, SemanticContract, SourceSnapshot,
)
from fasteranything.execution.paths import resolve_workspace_path
from fasteranything.execution.service import ExecutionService

from . import _toolchain
from .registry import BackendCapability
from .signature import RustSignature, validate_body

_TEMPLATE = Path(__file__).with_name("template")
_FILES = (
    "Cargo.toml", "Cargo.lock", "pyproject.toml", "src/lib.rs",
    "kernel/Cargo.toml", "kernel/src/lib.rs", "wrapper.py.in",
)
_BUILD_FLAGS = ["build", "--release", "--locked"]


def _digest(path: str, content: bytes) -> FileDigest:
    return FileDigest(path=path, sha256=hashlib.sha256(content).hexdigest())


def _wheel_binary(path: Path, module_name: str, suffixes: list[str]) -> tuple[str, bytes]:
    """Read only the named extension, checking its wheel RECORD before publication."""
    expected = {module_name + suffix for suffix in suffixes}
    members = expected | {f"{module_name}/{name}" for name in expected}
    try:
        with zipfile.ZipFile(path) as wheel:
            entries = wheel.namelist()
            binaries = [name for name in entries if name in members]
            records = [name for name in entries if re.fullmatch(r"[^/]+\.dist-info/RECORD", name)]
            if len(binaries) != 1 or len(records) != 1:
                raise IntegrityError("wheel must contain one named extension and one RECORD")
            member = binaries[0]
            if wheel.getinfo(member).file_size > 128 * 1024 * 1024:
                raise IntegrityError("native extension exceeds the artifact size limit")
            record = wheel.read(records[0]).decode("utf-8")
            rows = [row for row in csv.reader(io.StringIO(record)) if row and row[0] == member]
            data = wheel.read(member)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            if rows != [[member, "sha256=" + digest, str(len(data))]]:
                raise IntegrityError("wheel RECORD does not match native extension")
            return PurePosixPath(member).name, data
    except (zipfile.BadZipFile, UnicodeError, csv.Error, OSError) as exc:
        raise IntegrityError("invalid release wheel") from exc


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


class RustBackend:
    language = "Rust"

    def __init__(
        self, workspace: Path, execution: ExecutionService, *, python: str | Path = sys.executable,
    ):
        self.workspace = workspace.resolve(strict=True)
        self.execution = execution
        self.python = str(python)

    def capabilities(self) -> BackendCapability:
        return _toolchain.probe(self.workspace, self.execution, self.python).capability()

    def _root(self, candidate_id: str) -> Path:
        if not re.fullmatch(r"rust_[0-9a-f]{32}", candidate_id):
            raise IntegrityError("invalid Rust candidate ID")
        root = self.workspace / "candidates" / candidate_id
        if root != resolve_workspace_path(self.workspace, self._relative(root)):
            raise IntegrityError("unexpected Rust candidate directory")
        return root

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.workspace).as_posix()

    def prepare(
        self, *, signature: RustSignature, rust_body: str, source: FileDigest,
        semantic_contract: SemanticContract, model: str, prompt_version: str, fixture: bool,
    ) -> PreparedCandidate:
        verify_files(self.workspace, [source])
        if signature.contract_sha256 != compute_request_sha256(semantic_contract.model_dump(mode="json")):
            raise IntegrityError("Rust signature belongs to a different semantic contract")
        if not model.strip() or not prompt_version.strip():
            raise ValueError("candidate model and prompt version are required")
        validate_body(rust_body)
        key = uuid.uuid4().hex
        candidate_id = f"rust_{key}"
        module = f"fa_{key}"
        root = self._root(candidate_id)
        templates = {name: (_TEMPLATE / name).read_bytes() for name in _FILES}
        template_hash = compute_request_sha256({
            name: hashlib.sha256(data).hexdigest() for name, data in templates.items()
        })
        sources = dict(templates)
        sources["Cargo.toml"] = sources["Cargo.toml"].replace(b"fa_native_template", module.encode())
        lib = sources["src/lib.rs"].decode().replace("fa_native_template", module)
        sources["src/lib.rs"] = signature.render_binding(lib).encode()
        sources["kernel/src/lib.rs"] = sources["kernel/src/lib.rs"].replace(
            b"FA_SIGNATURE", signature.declaration.encode()
        )
        sources["kernel/src/body.rs"] = ("{\n" + rust_body + "\n}\n").encode()
        root.mkdir(parents=True, exist_ok=False)
        digests = []
        try:
            for name, data in sources.items():
                path = root / "crate" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                digests.append(_digest(self._relative(path), data))
        except BaseException:
            shutil.rmtree(root)
            raise
        return PreparedCandidate(candidate_id, module, source, signature, model, prompt_version,
                                 fixture, template_hash, tuple(digests))

    def build(
        self, prepared: PreparedCandidate, *, cancel_token: str | None = None,
    ) -> BuildResult:
        # The service's OS lock survives neither a crash nor a killed supervisor.
        # Hold it through publication so a retry can safely reclaim an incomplete build.
        with self.execution.acquire_exclusive_benchmark_slot(prepared.candidate_id):
            return self._build_locked(prepared, cancel_token)

    def _build_locked(self, prepared: PreparedCandidate, cancel_token: str | None) -> BuildResult:
        root = self._root(prepared.candidate_id)
        verify_files(self.workspace, [prepared.source, *prepared.files])
        final = root / "artifact"
        work = root / ".building"
        self._discard_intermediates(work)
        if final.is_dir():
            existing = self.describe_artifact(prepared)
            return self._read_build(existing)
        tools = _toolchain.probe(self.workspace, self.execution, self.python)
        if tools.reasons:
            return BuildResult(candidate_id=prepared.candidate_id, status="BLOCKED", exit_code=-1,
                               artifacts=[], diagnostics=tools.reasons)
        work.mkdir(exist_ok=False)
        try:
            if final.is_dir():
                return self._read_build(self.describe_artifact(prepared))
            wheels = work / "wheels"
            wheels.mkdir()
            target_dir = self._target_dir(prepared)
            options = [*_BUILD_FLAGS, "--interpreter", tools.paths["python"], "--out", str(wheels)]
            with ExitStack() as scratch:
                # Both Windows linkers and PyO3 generate intermediate object/import-library paths.
                # Keep these short and ASCII when the workspace includes non-ASCII components.
                target = tools.versions.get("target", "")
                if "-windows-" in target and not str(target_dir).isascii():
                    target_dir = Path(scratch.enter_context(TemporaryDirectory(prefix="fa-rust-target-")))
                    if target.endswith("windows-gnu") and not str(target_dir).isascii():
                        return BuildResult(candidate_id=prepared.candidate_id, status="BLOCKED",
                                           exit_code=-1, artifacts=[], diagnostics=[
                                               "MinGW linker requires an ASCII temporary directory (TMP/TEMP)"
                                           ])
                process = self.execution.run_process(ExecutionRequest(
                    argv=[tools.paths["maturin"], *options],
                    cwd=self._relative(root / "crate"),
                    env={**tools.env, "CARGO_TARGET_DIR": str(target_dir)},
                    timeout_ms=300_000, cancel_token=cancel_token, output_limit_bytes=131072,
                ))
            if process.status != "COMPLETED" or process.returncode != 0:
                return _build_failure(prepared.candidate_id, process)
            verify_files(self.workspace, [prepared.source, *prepared.files])
            built_wheels = list(wheels.glob("*.whl"))
            if len(built_wheels) != 1:
                raise IntegrityError("expected exactly one release wheel")
            return self._publish(prepared, tools, built_wheels[0], work / "publish", final)
        finally:
            self._discard_intermediates(work)

    def _publish(
        self, prepared: PreparedCandidate, tools: _toolchain.RustTools, wheel: Path,
        stage: Path, final: Path,
    ) -> BuildResult:
        name, extension = _wheel_binary(wheel, prepared.module_name, tools.suffixes)
        stage.mkdir()

        def save(name: str, content: bytes) -> FileDigest:
            file = stage / name
            with file.open("xb") as stream:
                stream.write(content)
            return _digest(self._relative(final / name), content)

        binary = save(name, extension)
        wheel_file = save(wheel.name, wheel.read_bytes())
        crate = final.parent / "crate"
        wrapper_text = (crate / "wrapper.py.in").read_text(encoding="utf-8")
        wrapper_text = (wrapper_text.replace("FA_MODULE", repr(prepared.module_name))
                        .replace("FA_BINARY", repr(name)).replace("FA_SHA256", repr(binary.sha256))
                        .replace("FA_PARAMETERS", repr([asdict(p) for p in prepared.signature.parameters])))
        wrapper = save("wrapper.py", wrapper_text.encode())
        files = {f.path: f for f in prepared.files}
        provenance = BuildProvenance(
            source=prepared.source, target=prepared.signature.target, target_language="Rust",
            model=prepared.model, prompt_version=prepared.prompt_version, fixture=prepared.fixture,
            module_name=prepared.module_name, template_sha256=prepared.template_sha256,
            generated_source=files[self._relative(crate / "kernel/src/body.rs")],
            lockfile=files[self._relative(crate / "Cargo.lock")],
            semantic_contract_sha256=prepared.signature.contract_sha256,
            toolchain=tools.versions,
            build_options=[*_BUILD_FLAGS, "--interpreter", "<project-python>", "--out", "<wheels>"],
        )
        artifacts = [*prepared.files, wheel_file, binary, wrapper]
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
        if not provenance or artifact.candidate_id != candidate_id:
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

    def _target_dir(self, prepared: PreparedCandidate) -> Path:
        expected = self.workspace / ".fa-target" / prepared.candidate_id
        target = resolve_workspace_path(self.workspace, self._relative(expected))
        if target != expected or target.is_symlink() or target.is_junction():
            raise IntegrityError("unexpected Rust build target directory")
        return target

    def _discard_intermediates(self, path: Path) -> None:
        if (path != resolve_workspace_path(self.workspace, self._relative(path))
                or path.is_symlink() or path.is_junction()):
            raise IntegrityError("unexpected Rust build scratch directory")
        if path.exists():
            shutil.rmtree(path)

    def cleanup(self, prepared: PreparedCandidate) -> None:
        """Release this candidate's Cargo intermediates; published artifacts stay addressable."""
        root = self._root(prepared.candidate_id)
        with self.execution.acquire_exclusive_benchmark_slot(prepared.candidate_id):
            self._discard_intermediates(root / ".building")
            self._discard_intermediates(self._target_dir(prepared))


def _build_failure(candidate_id: str, process: ExecutionResult) -> BuildResult:
    # Expose compiler codes and categories. Raw Cargo output can contain absolute private paths.
    stderr = process.stderr.decode("utf-8", errors="replace")
    codes = set(re.findall(r"(?m)^error\[(E[0-9]{4})\]", stderr))
    codes.update(re.findall(r"\b(?:LNK\d{4}|os error \d+|UnicodeEncodeError|UnicodeDecodeError)\b", stderr))
    reason = (f"maturin exited with code {process.returncode}" if process.status == "COMPLETED"
              else f"release process ended with {process.status}")
    diagnostics = [reason, *sorted(codes)]
    status: Literal["FAILED", "BLOCKED", "CANCELLED"] = "FAILED"
    if process.status == "CANCELLED":
        status = "CANCELLED"
    elif any(marker in stderr.lower() for marker in (
        "failed to download", "could not resolve host", "failed to get successful http response",
        "linker not found", "link.exe' not found", "link.exe\x60 not found",
    )):
        status = "BLOCKED"
        diagnostics.append("build dependency or linker unavailable")
    return BuildResult(candidate_id=candidate_id, status=status,
                       exit_code=process.returncode if process.returncode else -1,
                       artifacts=[], diagnostics=diagnostics)
