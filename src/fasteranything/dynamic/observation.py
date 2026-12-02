"""Isolated execution observation adapter delegating to ExecutionService."""

from __future__ import annotations

import base64
import hashlib
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any, cast

from fasteranything.contracts.canonical import IntegrityError, load_strict_json
from fasteranything.contracts.envelopes import DynamicInput, RequestEnvelope, verify_request_files
from fasteranything.contracts.execution_models import (
    ExecutionRequest,
    ExecutionResult,
    WorkerBatchRequest,
    WorkerBatchResult,
    WorkerItem,
)
from fasteranything.contracts.models import CandidateArtifact, FileDigest
from fasteranything.execution.paths import resolve_workspace_path
from fasteranything.execution.service import ExecutionService

from .models import (
    FileChange,
    FunctionCaseSpec,
    IntegrationCaseSpec,
    ObservedCall,
    ObservedProcess,
)

# Executed strictly inside isolated ExecutionService worker processes, never in the parent.
_PROBE_SOURCE = '''
from __future__ import annotations

import copy
import ctypes
import hashlib
import importlib
import importlib.util
import json
import sys
import types
from pathlib import Path

from fasteranything.contracts.tagged_codec import decode, encode

_SPY_INSTALLED = False
_NATIVE_SYMBOL_CALLS = 0
_SYMBOL_ENTRIES: list[str] = []
_LOADED_NATIVE_FILES: dict[str, str] = {}
_WRAPPED_MODULES: set[int] = set()


def _sha256_file(path: Path) -> str | None:
    try:
        if path.is_file():
            with path.open("rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest()
    except OSError:
        return None
    return None


def _record_loaded_path(path_str: str) -> None:
    p = Path(path_str)
    if p.suffix.lower() not in {".dll", ".pyd", ".so", ".dylib"}:
        return
    key = str(p.resolve()) if p.exists() else path_str
    if key not in _LOADED_NATIVE_FILES:
        digest = _sha256_file(p)
        if digest is not None:
            _LOADED_NATIVE_FILES[key] = digest


def _windows_loaded_modules() -> list[tuple[str, str]]:
    if sys.platform != "win32":
        return []
    results: list[tuple[str, str]] = []
    try:
        psapi = ctypes.WinDLL("psapi")
        kernel32 = ctypes.WinDLL("kernel32")
        hproc = kernel32.GetCurrentProcess()
        arr = (ctypes.c_void_p * 1024)()
        needed = ctypes.c_ulong(0)
        if psapi.EnumProcessModules(hproc, arr, ctypes.sizeof(arr), ctypes.byref(needed)):
            count = min(len(arr), needed.value // ctypes.sizeof(ctypes.c_void_p))
            buf = ctypes.create_unicode_buffer(1024)
            for idx in range(count):
                if psapi.GetModuleFileNameExW(hproc, arr[idx], buf, len(buf)):
                    path = Path(buf.value)
                    if path.suffix.lower() in {".dll", ".pyd"}:
                        digest = _sha256_file(path)
                        if digest is not None:
                            results.append((str(path), digest))
    except Exception:
        pass
    return results


def _wrap_native_callable(fn, label: str, expected_sha: str | None, module_sha: str | None):
    if getattr(fn, "__fa_wrapped__", False):
        return fn

    def _wrapped(*args, **kwargs):
        global _NATIVE_SYMBOL_CALLS
        if expected_sha is None or module_sha == expected_sha:
            _NATIVE_SYMBOL_CALLS += 1
            if label not in _SYMBOL_ENTRIES:
                _SYMBOL_ENTRIES.append(label)
        return fn(*args, **kwargs)

    setattr(_wrapped, "__fa_wrapped__", True)
    return _wrapped


def _instrument_extension_modules(expected_sha: str | None) -> None:
    for mod_name, mod in list(sys.modules.items()):
        if not isinstance(mod, types.ModuleType):
            continue
        mod_file = getattr(mod, "__file__", None)
        if not mod_file:
            continue
        p = Path(mod_file)
        if p.suffix.lower() not in {".pyd", ".so"}:
            continue
        digest = _sha256_file(p)
        if digest:
            _LOADED_NATIVE_FILES[str(p.resolve())] = digest
        if id(mod) in _WRAPPED_MODULES:
            continue
        _WRAPPED_MODULES.add(id(mod))
        for attr_name in dir(mod):
            if attr_name.startswith("__"):
                continue
            try:
                attr = getattr(mod, attr_name)
            except Exception:
                continue
            if isinstance(attr, types.BuiltinFunctionType):
                try:
                    setattr(
                        mod,
                        attr_name,
                        _wrap_native_callable(attr, f"{mod_name}.{attr_name}", expected_sha, digest),
                    )
                except Exception:
                    pass


def _install_ctypes_spy(expected_sha: str | None) -> None:
    global _SPY_INSTALLED
    if _SPY_INSTALLED:
        return
    _SPY_INSTALLED = True
    orig_cdll_init = ctypes.CDLL.__init__
    orig_cdll_getitem = ctypes.CDLL.__getitem__

    def _patched_init(self, name, *args, **kwargs):
        orig_cdll_init(self, name, *args, **kwargs)
        if isinstance(name, (str, Path)):
            _record_loaded_path(str(name))

    def _patched_getitem(self, name_or_ordinal):
        func = orig_cdll_getitem(self, name_or_ordinal)
        dll_name = getattr(self, "_name", "")
        dll_sha = _LOADED_NATIVE_FILES.get(str(Path(dll_name).resolve())) if dll_name else None
        if dll_sha is None and dll_name:
            dll_sha = _sha256_file(Path(dll_name))
            if dll_sha and dll_name:
                _LOADED_NATIVE_FILES[str(Path(dll_name).resolve())] = dll_sha
        if getattr(func, "__fa_wrapped__", False):
            return func
        orig_call = func.__call__

        class _FuncSpy:
            __fa_wrapped__ = True

            def __init__(self, target):
                self._target = target

            def __getattr__(self, item):
                return getattr(self._target, item)

            def __setattr__(self, item, val):
                if item == "_target":
                    object.__setattr__(self, item, val)
                else:
                    setattr(self._target, item, val)

            def __call__(self, *args, **kwargs):
                global _NATIVE_SYMBOL_CALLS
                if expected_sha is None or dll_sha == expected_sha:
                    _NATIVE_SYMBOL_CALLS += 1
                    label = f"{Path(dll_name).name}:{name_or_ordinal}"
                    if label not in _SYMBOL_ENTRIES:
                        _SYMBOL_ENTRIES.append(label)
                return self._target(*args, **kwargs)

        _ = orig_call
        return _FuncSpy(func)

    ctypes.CDLL.__init__ = _patched_init
    ctypes.CDLL.__getitem__ = _patched_getitem


def _load_target_module(module_path: Path) -> types.ModuleType:
    parent = str(module_path.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    name = f"_fa_target_{module_path.stem}"
    spec = importlib.util.spec_from_file_location(name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load module {module_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _read_counter(obj, attr: str) -> int | None:
    val = getattr(obj, attr, None)
    return int(val) if isinstance(val, int) and not isinstance(val, bool) else None


def _get_counters(mod, fn) -> tuple[int | None, int | None]:
    for owner in (fn, getattr(fn, "__self__", None), mod):
        if owner is None:
            continue
        nc = _read_counter(owner, "native_calls")
        fc = _read_counter(owner, "fallback_calls")
        if nc is not None or fc is not None:
            return nc, fc
    return None, None


def _collect_container_ids(obj, seen: set[int]) -> None:
    if isinstance(obj, (list, dict, bytearray, set)):
        seen.add(id(obj))
        if isinstance(obj, list):
            for item in obj:
                _collect_container_ids(item, seen)
        elif isinstance(obj, dict):
            for item in obj.values():
                _collect_container_ids(item, seen)
    elif isinstance(obj, tuple):
        for item in obj:
            _collect_container_ids(item, seen)


def _aliases_any(obj, ids: set[int]) -> bool:
    if id(obj) in ids:
        return True
    if isinstance(obj, (list, tuple)):
        return any(_aliases_any(item, ids) for item in obj)
    if isinstance(obj, dict):
        return any(_aliases_any(item, ids) for item in obj.values())
    return False


def _strict_equal(a, b) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_strict_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, tuple):
        return len(a) == len(b) and all(_strict_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, float):
        import math
        if math.isnan(a) and math.isnan(b):
            return True
        if a == 0.0 and b == 0.0:
            return math.copysign(1.0, a) == math.copysign(1.0, b)
    return a == b


def run_case(spec: dict) -> dict:
    global _NATIVE_SYMBOL_CALLS
    expected_sha = spec.get("expected_binary_sha256")
    _install_ctypes_spy(expected_sha)
    mod_path = Path(spec["module_path"]).resolve()
    mod = _load_target_module(mod_path)
    _instrument_extension_modules(expected_sha)
    fn = getattr(mod, spec["function"])

    # _worker.py already decodes item.args with tagged_codec.decode before calling run_case.
    args = list(spec.get("args", []))
    kwargs = dict(spec.get("kwargs", {}))
    for group in spec.get("alias_groups", []):
        if len(group) >= 2:
            anchor = args[group[0]]
            for idx in group[1:]:
                args[idx] = anchor

    pre_args = copy.deepcopy(args)
    pre_kwargs = copy.deepcopy(kwargs)
    input_ids: set[int] = set()
    _collect_container_ids(args, input_ids)
    _collect_container_ids(kwargs, input_ids)

    before_nc, before_fc = _get_counters(mod, fn)
    before_spy_calls = _NATIVE_SYMBOL_CALLS
    before_entries_len = len(_SYMBOL_ENTRIES)

    status = "RETURNED"
    raw_val = None
    exc_type = None
    ret_alias = False
    try:
        res = fn(*args, **kwargs)
        ret_alias = _aliases_any(res, input_ids)
        raw_val = res
    except Exception as exc:
        status = "RAISED"
        exc_type = type(exc).__qualname__

    after_nc, after_fc = _get_counters(mod, fn)
    after_spy_calls = _NATIVE_SYMBOL_CALLS

    delta_spy = after_spy_calls - before_spy_calls
    delta_nc = (after_nc - before_nc) if (after_nc is not None and before_nc is not None) else None
    delta_fc = (after_fc - before_fc) if (after_fc is not None and before_fc is not None) else None

    if delta_spy > 0:
        native_calls = delta_spy
    elif delta_nc is not None:
        native_calls = max(0, delta_nc)
    else:
        native_calls = None

    fallback_calls = max(0, delta_fc) if delta_fc is not None else None

    mutated = (not _strict_equal(args, pre_args)) or (not _strict_equal(kwargs, pre_kwargs))
    alias_preserved = True
    for group in spec.get("alias_groups", []):
        if len(group) >= 2:
            anchor = args[group[0]]
            if not all(args[idx] is anchor for idx in group[1:]):
                alias_preserved = False

    for wpath, wsha in _windows_loaded_modules():
        _LOADED_NATIVE_FILES.setdefault(wpath, wsha)

    loaded_binaries = [
        {"path": Path(p).name, "sha256": sha}
        for p, sha in sorted(_LOADED_NATIVE_FILES.items())
    ]

    # _worker.py encodes the entire returned dict with tagged_codec.encode once.
    return {
        "status": status,
        "value": raw_val,
        "exception_type": exc_type,
        "post_args": args,
        "post_kwargs": kwargs,
        "mutated": mutated,
        "return_aliases_input": ret_alias,
        "arg_aliases_preserved": alias_preserved,
        "native_calls": native_calls,
        "fallback_calls": fallback_calls,
        "loaded_binaries": loaded_binaries,
        "symbol_entries": list(_SYMBOL_ENTRIES[before_entries_len:]),
    }
'''

_WORKLOAD_RUNNER_SOURCE = '''
from __future__ import annotations

import ast
import ctypes
import hashlib
import importlib.util
import json
import runpy
import sys
import types
from pathlib import Path

sys.dont_write_bytecode = True

_NATIVE_SYMBOL_CALLS = 0
_FALLBACK_CALLS = 0
_SYMBOL_ENTRIES: list[str] = []
_LOADED_NATIVE_FILES: dict[str, str] = {}
_WRAPPED_MODULES: set[int] = set()


def _sha256_file(path: Path) -> str | None:
    try:
        if path.is_file():
            with path.open("rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest()
    except OSError:
        return None
    return None


def _windows_loaded_modules() -> list[tuple[str, str]]:
    if sys.platform != "win32":
        return []
    results: list[tuple[str, str]] = []
    try:
        psapi = ctypes.WinDLL("psapi")
        kernel32 = ctypes.WinDLL("kernel32")
        hproc = kernel32.GetCurrentProcess()
        arr = (ctypes.c_void_p * 1024)()
        needed = ctypes.c_ulong(0)
        if psapi.EnumProcessModules(hproc, arr, ctypes.sizeof(arr), ctypes.byref(needed)):
            count = min(len(arr), needed.value // ctypes.sizeof(ctypes.c_void_p))
            buf = ctypes.create_unicode_buffer(1024)
            for idx in range(count):
                if psapi.GetModuleFileNameExW(hproc, arr[idx], buf, len(buf)):
                    path = Path(buf.value)
                    if path.suffix.lower() in {".dll", ".pyd"}:
                        digest = _sha256_file(path)
                        if digest is not None:
                            results.append((str(path), digest))
    except Exception:
        pass
    return results


def _install_spies(expected_sha: str | None) -> None:
    orig_cdll_init = ctypes.CDLL.__init__
    orig_cdll_getitem = ctypes.CDLL.__getitem__

    def _patched_init(self, name, *args, **kwargs):
        orig_cdll_init(self, name, *args, **kwargs)
        if isinstance(name, (str, Path)):
            p = Path(name)
            digest = _sha256_file(p)
            if digest:
                _LOADED_NATIVE_FILES[str(p.resolve())] = digest

    def _patched_getitem(self, name_or_ordinal):
        func = orig_cdll_getitem(self, name_or_ordinal)
        dll_name = getattr(self, "_name", "")
        dll_sha = _LOADED_NATIVE_FILES.get(str(Path(dll_name).resolve())) if dll_name else None
        if dll_sha is None and dll_name:
            dll_sha = _sha256_file(Path(dll_name))
            if dll_sha:
                _LOADED_NATIVE_FILES[str(Path(dll_name).resolve())] = dll_sha
        if getattr(func, "__fa_wrapped__", False):
            return func

        class _FuncSpy:
            __fa_wrapped__ = True

            def __init__(self, target):
                self._target = target

            def __getattr__(self, item):
                return getattr(self._target, item)

            def __setattr__(self, item, val):
                if item == "_target":
                    object.__setattr__(self, item, val)
                else:
                    setattr(self._target, item, val)

            def __call__(self, *args, **kwargs):
                global _NATIVE_SYMBOL_CALLS
                if expected_sha is None or dll_sha == expected_sha:
                    _NATIVE_SYMBOL_CALLS += 1
                    label = f"{Path(dll_name).name}:{name_or_ordinal}"
                    if label not in _SYMBOL_ENTRIES:
                        _SYMBOL_ENTRIES.append(label)
                return self._target(*args, **kwargs)

        return _FuncSpy(func)

    ctypes.CDLL.__init__ = _patched_init
    ctypes.CDLL.__getitem__ = _patched_getitem


def _instrument_extensions(expected_sha: str | None) -> None:
    for mod_name, mod in list(sys.modules.items()):
        if not isinstance(mod, types.ModuleType):
            continue
        mod_file = getattr(mod, "__file__", None)
        if not mod_file:
            continue
        p = Path(mod_file)
        if p.suffix.lower() not in {".pyd", ".so"}:
            continue
        digest = _sha256_file(p)
        if digest:
            _LOADED_NATIVE_FILES[str(p.resolve())] = digest
        if id(mod) in _WRAPPED_MODULES:
            continue
        _WRAPPED_MODULES.add(id(mod))
        for attr_name in dir(mod):
            if attr_name.startswith("__"):
                continue
            try:
                attr = getattr(mod, attr_name)
            except Exception:
                continue
            if isinstance(attr, types.BuiltinFunctionType):
                def _make_proxy(target, label, mod_sha):
                    def _proxy(*args, **kwargs):
                        global _NATIVE_SYMBOL_CALLS
                        if expected_sha is None or mod_sha == expected_sha:
                            _NATIVE_SYMBOL_CALLS += 1
                            if label not in _SYMBOL_ENTRIES:
                                _SYMBOL_ENTRIES.append(label)
                        return target(*args, **kwargs)
                    setattr(_proxy, "__fa_wrapped__", True)
                    return _proxy
                try:
                    setattr(mod, attr_name, _make_proxy(attr, f"{mod_name}.{attr_name}", digest))
                except Exception:
                    pass


def _read_counter(obj, attr: str) -> int | None:
    val = getattr(obj, attr, None)
    return int(val) if isinstance(val, int) and not isinstance(val, bool) else None


def main() -> int:
    meta = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    sideband_path = Path(meta["sideband_path"])
    entrypoint = Path(meta["entrypoint"]).resolve()
    target_module = Path(meta["target_module"]).resolve()
    wrapper_path = Path(meta["wrapper_path"]).resolve()
    target_function = meta["target_function"]
    expected_sha = meta.get("expected_binary_sha256")
    prog_argv = meta["argv"]

    _install_spies(expected_sha)

    wrapper_parent = str(wrapper_path.parent)
    if wrapper_parent not in sys.path:
        sys.path.insert(0, wrapper_parent)
    wspec = importlib.util.spec_from_file_location("_fa_candidate_wrapper", wrapper_path)
    if wspec is None or wspec.loader is None:
        raise ImportError(f"cannot load wrapper {wrapper_path}")
    wmod = importlib.util.module_from_spec(wspec)
    sys.modules["_fa_candidate_wrapper"] = wmod
    wspec.loader.exec_module(wmod)
    _instrument_extensions(expected_sha)
    wrapper_fn = getattr(wmod, target_function)

    _HAS_WRAPPER_COUNTERS = False

    def _observed_wrapper(*args, **kwargs):
        nonlocal _HAS_WRAPPER_COUNTERS
        global _NATIVE_SYMBOL_CALLS, _FALLBACK_CALLS
        owner = getattr(wrapper_fn, "__self__", None) or wmod
        b_nc_raw = _read_counter(wrapper_fn, "native_calls")
        if b_nc_raw is None:
            b_nc_raw = _read_counter(owner, "native_calls")
        b_fc_raw = _read_counter(wrapper_fn, "fallback_calls")
        if b_fc_raw is None:
            b_fc_raw = _read_counter(owner, "fallback_calls")
        if b_nc_raw is not None or b_fc_raw is not None:
            _HAS_WRAPPER_COUNTERS = True
        b_nc = b_nc_raw or 0
        b_fc = b_fc_raw or 0
        try:
            return wrapper_fn(*args, **kwargs)
        finally:
            _instrument_extensions(expected_sha)
            a_nc = _read_counter(wrapper_fn, "native_calls")
            if a_nc is None:
                a_nc = _read_counter(owner, "native_calls")
            a_fc = _read_counter(wrapper_fn, "fallback_calls")
            if a_fc is None:
                a_fc = _read_counter(owner, "fallback_calls")
            if a_nc is not None or a_fc is not None:
                _HAS_WRAPPER_COUNTERS = True
            if a_nc is not None and a_nc > b_nc and _NATIVE_SYMBOL_CALLS == 0:
                _NATIVE_SYMBOL_CALLS += (a_nc - b_nc)
            if a_fc is not None and a_fc > b_fc:
                _FALLBACK_CALLS += (a_fc - b_fc)

    sys.argv = [str(entrypoint), *prog_argv[1:]]
    entry_parent = str(entrypoint.parent)
    if entry_parent not in sys.path:
        sys.path.insert(0, entry_parent)

    rc = 0
    try:
        if entrypoint == target_module:
            source = entrypoint.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(entrypoint))
            main_if = None
            pre_body = []
            for stmt in tree.body:
                if (
                    isinstance(stmt, ast.If)
                    and isinstance(stmt.test, ast.Compare)
                    and isinstance(stmt.test.left, ast.Name)
                    and stmt.test.left.id == "__name__"
                ):
                    main_if = stmt
                else:
                    pre_body.append(stmt)
            ns = {"__name__": "__main__", "__file__": str(entrypoint), "__package__": None}
            pre_mod = ast.Module(body=pre_body, type_ignores=[])
            exec(compile(pre_mod, str(entrypoint), "exec"), ns)
            ns[target_function] = _observed_wrapper
            if main_if is not None:
                post_mod = ast.Module(body=main_if.body, type_ignores=[])
                exec(compile(post_mod, str(entrypoint), "exec"), ns)
        else:
            tmod_name = target_module.stem
            tspec = importlib.util.spec_from_file_location(tmod_name, target_module)
            if tspec is not None and tspec.loader is not None:
                tmod = importlib.util.module_from_spec(tspec)
                sys.modules[tmod_name] = tmod
                tspec.loader.exec_module(tmod)
                setattr(tmod, target_function, _observed_wrapper)
            runpy.run_path(str(entrypoint), run_name="__main__")
    except SystemExit as exc:
        if exc.code is None:
            rc = 0
        elif isinstance(exc.code, int):
            rc = exc.code
        else:
            print(exc.code, file=sys.stderr)
            rc = 1
    finally:
        for wpath, wsha in _windows_loaded_modules():
            _LOADED_NATIVE_FILES.setdefault(wpath, wsha)
        obs_native = _NATIVE_SYMBOL_CALLS if (_NATIVE_SYMBOL_CALLS > 0 or _HAS_WRAPPER_COUNTERS) else None
        obs_fallback = _FALLBACK_CALLS if (_FALLBACK_CALLS > 0 or _HAS_WRAPPER_COUNTERS) else None
        report = {
            "native_calls": obs_native,
            "fallback_calls": obs_fallback,
            "loaded_binaries": [
                {"path": Path(p).name, "sha256": sha}
                for p, sha in sorted(_LOADED_NATIVE_FILES.items())
            ],
            "symbol_entries": _SYMBOL_ENTRIES,
        }
        sideband_path.write_text(json.dumps(report), encoding="utf-8")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_artifact_binding(workspace: Path, request: RequestEnvelope) -> CandidateArtifact:
    """Verify request workspace files and build/wrapper/binary metadata binding."""
    verify_request_files(workspace, request)
    artifact = CandidateArtifact.model_validate(request.payload["artifact"])

    # Verify wrapper, build, binary appear consistently if listed in candidate_manifest.
    manifest_map = {entry.path: entry.sha256 for entry in artifact.candidate_manifest.files}
    for label, digest in (
        ("wrapper", artifact.wrapper),
        ("build", artifact.build),
        ("binary", artifact.binary),
    ):
        if digest.path in manifest_map and manifest_map[digest.path] != digest.sha256:
            raise IntegrityError(f"{label} digest differs from candidate_manifest")

    # If build metadata is JSON, validate any declared bindings against the request artifact.
    build_path = resolve_workspace_path(workspace, artifact.build.path)
    raw_build = build_path.read_bytes()
    if raw_build.lstrip().startswith(b"{"):
        try:
            build_meta = load_strict_json(raw_build)
        except ValueError as exc:
            raise IntegrityError("invalid candidate build metadata JSON") from exc
        if isinstance(build_meta, dict):
            if "candidate_id" in build_meta and build_meta["candidate_id"] != artifact.candidate_id:
                raise IntegrityError("build metadata candidate_id mismatch")
            if "wrapper_sha256" in build_meta and build_meta["wrapper_sha256"] != artifact.wrapper.sha256:
                raise IntegrityError("build metadata wrapper_sha256 mismatch")
            if "binary_sha256" in build_meta and build_meta["binary_sha256"] != artifact.binary.sha256:
                raise IntegrityError("build metadata binary_sha256 mismatch")
            if (
                "source_manifest_sha256" in build_meta
                and build_meta["source_manifest_sha256"] != request.source_manifest_sha256
            ):
                raise IntegrityError("build metadata source_manifest_sha256 mismatch")
            if "entrypoint" in build_meta and build_meta["entrypoint"] != request.requested_scope:
                raise IntegrityError("build metadata entrypoint mismatch")
    return artifact


class ObservationAdapter:
    """Run baseline and candidate checks exclusively via ExecutionService."""

    def __init__(self, workspace: Path, execution: ExecutionService) -> None:
        self.workspace = workspace.resolve(strict=True)
        self.execution = execution

    def _stage_workspace_copy(
        self,
        dest: Path,
        files_to_copy: list[FileDigest],
        extra_files: dict[str, str] | None = None,
    ) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        # Copy all non-hidden baseline/project data files in workspace so relative inputs work,
        # while ensuring verified request files match their declared hashes.
        for item in self.workspace.iterdir():
            if item.name.startswith(".fa") or item.name in {".git", ".venv", "__pycache__"}:
                continue
            target = dest / item.name
            if item.is_dir():
                shutil.copytree(item, target, dirs_exist_ok=True)
            elif item.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
        for fd in files_to_copy:
            src = resolve_workspace_path(self.workspace, fd.path)
            dst = dest / fd.path
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        if extra_files:
            for rel, content in extra_files.items():
                dst = resolve_workspace_path(dest, rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(content, encoding="utf-8")

    def observe_function_cases(
        self,
        *,
        run_input: DynamicInput,
        cases: list[FunctionCaseSpec],
        is_candidate: bool,
        timeout_ms: int,
        cancel_token: str | None = None,
    ) -> tuple[list[ObservedCall], str]:
        """Execute function cases in isolated worker batches with crash/timeout isolation."""
        if not cases:
            return [], "COMPLETED"

        files = list(run_input.source_manifest.files)
        if is_candidate:
            files.extend(run_input.artifact.candidate_manifest.files)
            files.extend([run_input.artifact.wrapper, run_input.artifact.build, run_input.artifact.binary])

        stage_rel = f".fa-dyn-fn-{uuid.uuid4().hex[:12]}"
        stage_dir = self.workspace / stage_rel
        results: list[ObservedCall] = [ObservedCall(status="NOT_RUN") for _ in cases]
        overall_status = "COMPLETED"

        try:
            self._stage_workspace_copy(stage_dir, files)
            probe_path = stage_dir / "_fa_probe.py"
            probe_path.write_text(_PROBE_SOURCE, encoding="utf-8")

            target_module_rel = (
                run_input.artifact.wrapper.path if is_candidate else cases[0].module_path
            )
            expected_sha = run_input.artifact.binary.sha256 if is_candidate else None

            offset = 0
            while offset < len(cases):
                slice_cases = cases[offset:]
                items = [
                    WorkerItem(
                        args=[
                            {
                                "module_path": target_module_rel,
                                "function": case.function,
                                "args": case.args,
                                "kwargs": case.kwargs,
                                "alias_groups": cast(list[Any], case.arg_alias_groups),
                                "expected_binary_sha256": expected_sha,
                            }
                        ]
                    )
                    for case in slice_cases
                ]
                batch: WorkerBatchResult = self.execution.run_worker_batch(
                    WorkerBatchRequest(
                        cwd=stage_rel,
                        module_path="_fa_probe.py",
                        function="run_case",
                        items=items,
                        timeout_ms=timeout_ms,
                        cancel_token=cancel_token,
                    )
                )

                interrupted_at: int | None = None
                for local_idx, item in enumerate(batch.items):
                    global_idx = offset + local_idx
                    if item.status == "RETURNED" and isinstance(item.value, dict):
                        payload = dict(item.value)
                        payload["elapsed_ns"] = item.elapsed_ns
                        results[global_idx] = ObservedCall.model_validate(payload)
                    elif item.status == "RAISED":
                        results[global_idx] = ObservedCall(
                            status="RAISED",
                            exception_type=item.exception_type,
                            elapsed_ns=item.elapsed_ns,
                        )
                    elif item.status == "INTERRUPTED":
                        mapped = (
                            "TIMEOUT"
                            if batch.status == "TIMEOUT"
                            else "CANCELLED"
                            if batch.status == "CANCELLED"
                            else "INTERRUPTED"
                        )
                        results[global_idx] = ObservedCall(
                            status=mapped,  # type: ignore[arg-type]
                            diagnostic=batch.process.diagnostic
                            or (f"returncode={batch.process.returncode}" if batch.process.returncode is not None else batch.status),
                        )
                        interrupted_at = global_idx
                        break
                    else:
                        # Worker crashed before starting this item (e.g. import error on item 0).
                        if batch.status in ("ERROR", "TIMEOUT", "CANCELLED") and local_idx == 0:
                            mapped = (
                                "TIMEOUT"
                                if batch.status == "TIMEOUT"
                                else "CANCELLED"
                                if batch.status == "CANCELLED"
                                else "ERROR"
                            )
                            results[global_idx] = ObservedCall(
                                status=mapped,  # type: ignore[arg-type]
                                diagnostic=batch.process.stderr.decode("utf-8", errors="replace")[:512]
                                or batch.process.diagnostic
                                or batch.status,
                            )
                            interrupted_at = global_idx
                        break

                if batch.status == "CANCELLED":
                    overall_status = "CANCELLED"
                    break
                if batch.status == "COMPLETED" and interrupted_at is None:
                    break

                overall_status = batch.status
                # Isolate remaining cases in a fresh worker after an item crash/timeout.
                if interrupted_at is not None and interrupted_at + 1 < len(cases):
                    offset = interrupted_at + 1
                    continue
                break
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

        return results, overall_status

    def observe_integration_case(
        self,
        *,
        run_input: DynamicInput,
        case: IntegrationCaseSpec,
        is_candidate: bool,
        timeout_ms: int,
        cancel_token: str | None = None,
    ) -> ObservedProcess:
        """Execute a full Python workload case in an isolated workspace copy via run_process."""
        files = list(run_input.source_manifest.files)
        if is_candidate:
            files.extend(run_input.artifact.candidate_manifest.files)
            files.extend([run_input.artifact.wrapper, run_input.artifact.build, run_input.artifact.binary])

        stage_rel = f".fa-dyn-int-{uuid.uuid4().hex[:12]}"
        stage_dir = self.workspace / stage_rel
        work_rel = f"{stage_rel}/work"
        work_dir = stage_dir / "work"
        meta_dir = stage_dir / "_meta"

        try:
            self._stage_workspace_copy(work_dir, files, case.staged_files)
            stdin_bytes = base64.b64decode(case.stdin_b64) if case.stdin_b64 else b""

            if not is_candidate:
                argv = [sys.executable, "-I", *case.argv]
                proc: ExecutionResult = self.execution.run_process(
                    ExecutionRequest(
                        argv=argv,
                        cwd=work_rel,
                        stdin=stdin_bytes,
                        timeout_ms=timeout_ms,
                        cancel_token=cancel_token,
                        env=case.env,
                        capture_manifest=True,
                    )
                )
                sideband: dict[str, Any] = {}
            else:
                meta_dir.mkdir(parents=True, exist_ok=True)
                runner_path = meta_dir / "runner.py"
                meta_path = meta_dir / "meta.json"
                sideband_path = meta_dir / "sideband.json"
                runner_path.write_text(_WORKLOAD_RUNNER_SOURCE, encoding="utf-8")
                import json

                meta_obj = {
                    "sideband_path": str(sideband_path),
                    "entrypoint": case.entrypoint,
                    "target_module": case.target_module_path,
                    "wrapper_path": run_input.artifact.wrapper.path,
                    "target_function": case.target_function,
                    "expected_binary_sha256": run_input.artifact.binary.sha256,
                    "argv": case.argv,
                }
                meta_path.write_text(json.dumps(meta_obj), encoding="utf-8")
                proc = self.execution.run_process(
                    ExecutionRequest(
                        argv=[sys.executable, "-I", "-B", str(runner_path), str(meta_path)],
                        cwd=work_rel,
                        stdin=stdin_bytes,
                        timeout_ms=timeout_ms,
                        cancel_token=cancel_token,
                        env=case.env,
                        capture_manifest=True,
                    )
                )
                if sideband_path.is_file():
                    sideband = load_strict_json(sideband_path.read_bytes())
                else:
                    sideband = {}

            changes = _diff_manifests(work_dir, proc.before_manifest or {}, proc.after_manifest or {})
            return ObservedProcess(
                status=proc.status,
                returncode=proc.returncode,
                stdout_b64=base64.b64encode(proc.stdout).decode("ascii"),
                stderr_b64=base64.b64encode(proc.stderr).decode("ascii"),
                stdout_truncated=proc.stdout_truncated,
                stderr_truncated=proc.stderr_truncated,
                file_changes=changes,
                native_calls=sideband.get("native_calls"),
                fallback_calls=sideband.get("fallback_calls"),
                loaded_binaries=[FileDigest.model_validate(b) for b in sideband.get("loaded_binaries", [])],
                symbol_entries=[str(s) for s in sideband.get("symbol_entries", [])],
                elapsed_ms=proc.elapsed_ms,
                diagnostic=proc.diagnostic,
            )
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)


def _diff_manifests(
    work_dir: Path, before: dict[str, str], after: dict[str, str]
) -> list[FileChange]:
    changes: list[FileChange] = []
    for path in sorted(set(before) | set(after)):
        if "/__pycache__/" in f"/{path}" or path.endswith(".pyc"):
            continue
        b_sha = before.get(path)
        a_sha = after.get(path)
        if b_sha is None and a_sha is not None:
            content = _read_bounded_b64(work_dir / path)
            changes.append(FileChange(path=path, kind="created", after_sha256=a_sha, content_b64=content))
        elif b_sha is not None and a_sha is None:
            changes.append(FileChange(path=path, kind="deleted", before_sha256=b_sha))
        elif b_sha != a_sha:
            content = _read_bounded_b64(work_dir / path)
            changes.append(
                FileChange(
                    path=path,
                    kind="modified",
                    before_sha256=b_sha,
                    after_sha256=a_sha,
                    content_b64=content,
                )
            )
    return changes


def _read_bounded_b64(path: Path, limit: int = 262_144) -> str | None:
    try:
        if path.is_file() and path.stat().st_size <= limit:
            return base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError:
        return None
    return None
