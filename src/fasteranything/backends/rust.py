"""Build one immutable PyO3 extension per candidate with the common execution service."""

import base64
import csv
import hashlib
import io
import re
import shutil
import uuid
import zipfile
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Literal

from fasteranything.contracts.canonical import (
    IntegrityError, compute_request_sha256,
)
from fasteranything.contracts.envelopes import verify_files
from fasteranything.contracts.execution_models import ExecutionRequest, ExecutionResult
from fasteranything.contracts.models import (
    BuildResult, FileDigest, SemanticContract,
)
from fasteranything.execution.paths import resolve_workspace_path

from . import _toolchain
from .artifact import ArtifactBackend, PreparedCandidate as PreparedCandidate, _digest
from .registry import BackendCapability
from .signature import RustSignature, validate_body

_TEMPLATE = Path(__file__).with_name("template")
_FILES = (
    "Cargo.toml", "Cargo.lock", "pyproject.toml", "src/lib.rs",
    "kernel/Cargo.toml", "kernel/src/lib.rs", "wrapper.py.in",
)
_BUILD_FLAGS = ["build", "--release", "--locked"]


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


class RustBackend(ArtifactBackend):
    language: Literal["Rust"] = "Rust"
    prefix = "rust"

    def capabilities(self) -> BackendCapability:
        with self.execution.acquire_exclusive_benchmark_slot(f"{self.prefix}-capabilities"):
            return _toolchain.probe(self.workspace, self.execution, self.python).capability()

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
        crate = final.parent / "crate"
        files = {f.path: f for f in prepared.files}
        return self._publish_artifact(
            prepared, stage=stage, final=final, binary_name=name, binary_data=extension,
            wrapper_template=(crate / "wrapper.py.in").read_text(encoding="utf-8"),
            generated_source=files[self._relative(crate / "kernel/src/body.rs")],
            lockfile=files[self._relative(crate / "Cargo.lock")], versions=tools.versions,
            options=[*_BUILD_FLAGS, "--interpreter", "<project-python>", "--out", "<wheels>"],
            extras=((wheel.name, wheel.read_bytes()),),
        )

    def _target_dir(self, prepared: PreparedCandidate) -> Path:
        expected = self.workspace / ".fa-target" / prepared.candidate_id
        target = resolve_workspace_path(self.workspace, self._relative(expected))
        if target != expected or target.is_symlink() or target.is_junction():
            raise IntegrityError("unexpected Rust build target directory")
        return target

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
