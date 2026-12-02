"""Prepare independent workload trees and check evidence from the trusted dispatch wrapper."""

import ast
import io
import os
import tokenize
from dataclasses import dataclass
from pathlib import Path

from fasteranything.contracts import ExecutionRequest, ExecutionResult, IntegrityError
from fasteranything.contracts.canonical import check_relative, load_strict_json, resolve_file
from fasteranything.contracts.models import ProjectManifest
from fasteranything.execution.paths import manifest as file_manifest
from fasteranything.execution.service import ExecutionService
from fasteranything.profiling.project import inventory, relocate_argv


@dataclass(frozen=True)
class CallEvidence:
    target_calls: int = 0
    native_calls: int = 0
    fallback_calls: int = 0
    loaded_binary_sha256: str | None = None
    reason: str | None = None
    binding_init_ns: int | None = None


def read_evidence(directory: Path, expected_hash: str) -> CallEvidence:
    target = native = fallback = 0
    init_times: list[int] = []
    observed = None
    for path in sorted(directory.glob("*.json")):
        try:
            row = load_strict_json(path.read_bytes())
            calls, hits, misses = (row[k] for k in ("target_calls", "native_calls", "fallback_calls"))
            if any(type(n) is not int or n < 0 for n in (calls, hits, misses)) or calls != hits + misses:
                return CallEvidence(reason="INVALID_COUNTS")
            digest = row["loaded_binary_sha256"]
            if "binding_init_ns" in row:
                value = row["binding_init_ns"]
                if type(value) is not int or value < 0:
                    return CallEvidence(reason="INVALID_RECEIPT")
                init_times.append(value)
            if (hits or digest is not None) and digest != expected_hash:
                return CallEvidence(reason="BINARY_HASH_MISMATCH")
        except (ValueError, TypeError, KeyError, OSError):
            return CallEvidence(reason="INVALID_RECEIPT")
        target += calls
        native += hits
        fallback += misses
        if digest:
            observed = digest
    return CallEvidence(target, native, fallback, observed, None if native else "NO_NATIVE_CALLS",
                        sum(init_times) if init_times else None)


def bind_in_copy(module: Path, target: str, wrapper: Path, receipts: Path | None = None,
                 all_fallback: bool = False, *, go_worker: bool = False) -> None:
    raw = module.read_bytes()
    encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    source = raw.decode(encoding)
    definitions = [node for node in ast.parse(source).body
                   if isinstance(node, ast.FunctionDef) and node.name == target]
    if len(definitions) != 1 or definitions[0].decorator_list or not definitions[0].end_lineno:
        raise ValueError("the native workload requires one undecorated, top-level target")
    # Insert before any caller (including the module's __main__ block). Use relative
    # paths so the artifact set and its copied entrypoint can move together.
    wrapper_path = Path(os.path.relpath(wrapper, module.parent)).as_posix()
    factory = "_fa_bind_candidate"
    while factory in source:
        factory += "_"
    lines = [
        f"def {factory}(original):",
        "    from pathlib import Path",
        "    from runpy import run_path",
        "    here = Path(__file__).resolve().parent",
        f"    bind = run_path(str(here / {wrapper_path!r}))['bind']",
    ]
    options = ", applied=True" if go_worker else ""
    if receipts is None:
        lines.append(f"    return bind(original{options})")
    else:
        lines[-1:-1] = ["    from time import perf_counter_ns", "    started = perf_counter_ns()"]
        location = Path(os.path.relpath(receipts, module.parent)).as_posix()
        lines.extend([
            "    import atexit, json, uuid",
            "    calls = {}",
            f"    receipt = here / {location!r} / (uuid.uuid4().hex + '.json')",
            "    def record():",
            "        receipt.write_text(json.dumps(calls), encoding='utf-8')",
            "    atexit.register(record)",
            f"    bound = bind(original, evidence=calls, all_fallback={all_fallback!r}{options})",
            "    calls['binding_init_ns'] = perf_counter_ns() - started",
            "    return bound",
        ])
    cells = source.splitlines(keepends=True)
    cells.insert(definitions[0].end_lineno, "\n" + "\n".join(lines) +
                 f"\n{target} = {factory}({target})\ndel {factory}\n")
    module.write_bytes("".join(cells).encode(encoding))


@dataclass
class Workload:
    project: Path
    workspace: Path
    manifest: ProjectManifest
    source_file: str
    target: str
    env: dict[str, str]
    stdin: bytes = b""
    timeout_ms: int = 30_000

    def receipt_dir(self, tree: Path) -> Path:
        return self.workspace / "receipts" / tree.parent.name

    def copy(self, name: str, *, wrapper: Path | None = None, record: bool = False,
             all_fallback: bool = False, go_worker: bool = False) -> Path:
        check_relative(name)
        if "/" in name or (all_fallback and not record):
            raise ValueError("invalid workload run")
        if self.workspace.resolve().is_relative_to(self.project.resolve()):
            raise ValueError("workload copies must be outside the project")
        tree = self.workspace / name / self.project.name
        tree.mkdir(parents=True, exist_ok=False)
        files = [*self.manifest.snapshot.files, *self.manifest.resources]
        if inventory(self.project, tree) != {item.path: item.sha256 for item in files}:
            raise IntegrityError("workload copy differs from the analyzed project")
        if wrapper is not None:
            receipts = self.receipt_dir(tree) if record else None
            if receipts:
                receipts.mkdir(parents=True, exist_ok=False)
            bind_in_copy(resolve_file(tree, self.source_file), self.target,
                         wrapper.resolve(strict=True), receipts, all_fallback, go_worker=go_worker)
        return tree

    def evidence(self, tree: Path, expected_hash: str) -> CallEvidence:
        return read_evidence(self.receipt_dir(tree), expected_hash)

    def run(self, execution: ExecutionService, tree: Path, *, capture_files: bool = False,
            delegates_execution: bool = False) -> ExecutionResult:
        argv = relocate_argv(self.manifest.argv, self.manifest.absolute_argv_indices,
                             tree, self.manifest.cwd)
        if self.manifest.interpreter:
            argv[0] = self.manifest.interpreter
        cwd = (tree / self.manifest.cwd).relative_to(self.workspace).as_posix()
        # A command in a subdirectory can change resources elsewhere in its project.
        # Hash the full copy outside the measured process lifetime.
        before = file_manifest(tree) if capture_files else None
        result = execution.run_process(ExecutionRequest(
            argv=argv, cwd=cwd, env=self.env, stdin=self.stdin, timeout_ms=self.timeout_ms,
            delegates_execution=delegates_execution,
        ))
        if capture_files:
            result.before_manifest = before
            result.after_manifest = file_manifest(tree)
        return result
