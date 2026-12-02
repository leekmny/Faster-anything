"""Release builds for the Go C ABI and the C++ nanobind extension."""
import hashlib
import re
import shutil
import sys
import uuid
from pathlib import Path
from typing import Literal

from fasteranything.contracts.canonical import IntegrityError, compute_request_sha256
from fasteranything.contracts.envelopes import verify_files
from fasteranything.contracts.execution_models import ExecutionRequest, ExecutionResult
from fasteranything.contracts.models import BuildResult, FileDigest, SemanticContract
from fasteranything.execution.service import ExecutionService

from . import native_tools
from .artifact import ArtifactBackend, PreparedCandidate, _digest
from .languages import render_cpp, render_go, templates, validate_numeric_body
from .registry import BackendCapability, BackendRegistry, TargetBackend
from .rust import RustBackend
from .signature import RustSignature


class NativeBackend(ArtifactBackend):
    def capabilities(self) -> BackendCapability:
        with self.execution.acquire_exclusive_benchmark_slot(f"{self.prefix}-capabilities"):
            return native_tools.probe(self.language, self.workspace, self.execution, self.python).capability()

    def prepare(self, *, signature: RustSignature, body: str, source: FileDigest,
                semantic_contract: SemanticContract, model: str, prompt_version: str,
                fixture: bool) -> PreparedCandidate:
        verify_files(self.workspace, [source])
        if signature.contract_sha256 != compute_request_sha256(semantic_contract.model_dump(mode="json")):
            raise IntegrityError("signature belongs to a different semantic contract")
        if not model.strip() or not prompt_version.strip():
            raise ValueError("candidate model and prompt version are required")
        validate_numeric_body(body, self.language)
        key = uuid.uuid4().hex
        candidate_id, module = f"{self.prefix}_{key}", f"fa_{key}"
        data = templates(self.language)
        files = (render_go(signature, body, data) if self.language == "Go"
                 else render_cpp(signature, body, data, module))
        template_hash = compute_request_sha256({
            name: hashlib.sha256(content.encode()).hexdigest() for name, content in data.items()
        })
        root = self._root(candidate_id)
        root.mkdir(parents=True, exist_ok=False)
        digests = []
        try:
            inputs = root / "src"
            inputs.mkdir()
            for name, content in files.items():
                path = inputs / name
                raw = content.encode()
                path.write_bytes(raw)
                digests.append(_digest(self._relative(path), raw))
        except BaseException:
            shutil.rmtree(root)
            raise
        return PreparedCandidate(candidate_id, module, source, signature, model, prompt_version,
                                 fixture, template_hash, tuple(digests))

    def _verify_inputs(self, inputs: Path, prepared: PreparedCandidate) -> None:
        verify_files(self.workspace, [prepared.source, *prepared.files])
        if {self._relative(path) for path in inputs.iterdir()} != {f.path for f in prepared.files}:
            raise IntegrityError("build source directory differs from the prepared manifest")

    def _build_locked(self, prepared: PreparedCandidate, cancel_token: str | None) -> BuildResult:
        root = self._root(prepared.candidate_id)
        final, work, inputs = root / "artifact", root / ".building", root / "src"
        self._verify_inputs(inputs, prepared)
        self._discard_intermediates(work)
        if final.is_dir():
            return self._read_build(self.describe_artifact(prepared))
        tools = native_tools.probe(self.language, self.workspace, self.execution, self.python)
        if tools.reasons:
            return BuildResult(candidate_id=prepared.candidate_id, status="BLOCKED", exit_code=-1,
                               artifacts=[], diagnostics=tools.reasons)
        work.mkdir()
        binary = work / (prepared.module_name + tools.suffix)
        files = {Path(f.path).name: f for f in prepared.files}
        try:
            if self.language == "Go":
                options = ["build", "-buildmode=c-shared", "-ldflags=-s -w", "-trimpath", "-buildvcs=false", "-mod=readonly"]
                steps = [[tools.paths["go"], *options, "-o", str(binary), "."]]
                lock, generated = "go.mod", "kernel.go"
            else:
                options = ["-G", tools.generator, "-DCMAKE_BUILD_TYPE=Release"]
                steps = [[tools.paths["cmake"], "-S", ".", "-B", str(work), *options,
                          "-DCMAKE_CXX_COMPILER=" + tools.paths["C++ compiler"],
                          "-DCMAKE_MAKE_PROGRAM=" + tools.paths["build driver"],
                          "-DPython_EXECUTABLE=" + tools.paths["python"],
                          "-Dnanobind_DIR=" + tools.paths["nanobind"]],
                         [tools.paths["cmake"], "--build", str(work), "--config", "Release", "--parallel", "2"]]
                lock, generated = "build.lock", "kernel.cpp"
            for step in steps:
                result = self.execution.run_process(ExecutionRequest(
                    argv=step, cwd=self._relative(inputs), env=tools.env, timeout_ms=300000,
                    output_limit_bytes=131072, cancel_token=cancel_token,
                ))
                if result.status != "COMPLETED" or result.returncode != 0:
                    return _failed(prepared.candidate_id, result, step[1] == "-S")
            if self.language == "C++":
                compiler, platform = (work / "compiler.txt").read_text(encoding="utf-8").splitlines()
                tools.versions.update(compiler=compiler, platform=platform)
                tools.versions["runtime"] = (
                    "MSVC release DLL CRT" if compiler.startswith("MSVC") else
                    "MinGW static C++ runtime" if sys.platform == "win32" else "system C++ runtime"
                )
            self._verify_inputs(inputs, prepared)
            if not binary.is_file():
                raise IntegrityError("release build did not produce the expected native binary")
            header = binary.with_suffix(".h")
            extras = ((header.name, header.read_bytes()),) if self.language == "Go" else ()
            return self._publish_artifact(
                prepared, stage=work / "publish", final=final, binary_name=binary.name,
                binary_data=binary.read_bytes(), wrapper_template=(inputs / "wrapper.py.in").read_text(encoding="utf-8"),
                generated_source=files[generated], lockfile=files[lock], versions=tools.versions,
                options=options, extras=extras,
            )
        finally:
            self._discard_intermediates(work)


def _failed(candidate_id: str, process: ExecutionResult, configure: bool) -> BuildResult:
    # Diagnostics sent to providers contain only public source names, line/column and compiler codes.
    output = (process.stderr + process.stdout).decode(errors="replace")
    locations = re.findall(r"\b(?:kernel\.(?:go|cpp)(?:[:(]\d+(?:[:,]\d+)?\)?)|[CL]\d{4})\b", output)
    status: Literal["FAILED", "BLOCKED", "CANCELLED"] = "FAILED"
    if configure or process.status == "ERROR":
        status = "BLOCKED"
    if process.status == "CANCELLED":
        status = "CANCELLED"
    message = f"release {'configuration' if configure else 'build'} {process.status}, exit {process.returncode}"
    return BuildResult(candidate_id=candidate_id, status=status, exit_code=process.returncode or -1,
                       artifacts=[], diagnostics=[message, *sorted(set(locations))])


class GoBackend(NativeBackend):
    language: Literal["Go"] = "Go"
    prefix = "go"


class CppBackend(NativeBackend):
    language: Literal["C++"] = "C++"
    prefix = "cpp"


def native_registry(root: Path, execution: ExecutionService, *, python: str | Path | None = None) -> BackendRegistry:
    selected = python or sys.executable
    return BackendRegistry(RustBackend(root, execution, python=selected),
                           GoBackend(root, execution, python=selected),
                           CppBackend(root, execution, python=selected))


def prepare_native(backend: TargetBackend, *, signature: RustSignature, body: str, source: FileDigest,
                   semantic_contract: SemanticContract, model: str, prompt_version: str,
                   fixture: bool) -> PreparedCandidate:
    key = "rust_body" if backend.language == "Rust" else "body"
    return backend.prepare(signature=signature, source=source, semantic_contract=semantic_contract,
                           model=model, prompt_version=prompt_version, fixture=fixture, **{key: body})
