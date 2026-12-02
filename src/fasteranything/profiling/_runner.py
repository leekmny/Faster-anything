"""Stdlib-only instrumentation launched by LocalExecutionService with the chosen interpreter."""

import cProfile
import importlib.machinery
import json
import os
import pstats
import runpy
import sys
from collections import defaultdict
from collections.abc import Callable
from functools import partial
from pathlib import Path
from time import perf_counter_ns
from types import CodeType, FrameType, ModuleType
from typing import Any


class ActiveIntervals:
    """Time the union of active target frames; nested targets and recursion enter it once."""

    def __init__(self, root: Path, targets: list[str]):
        self.targets = {}
        for target in targets:
            path, name = target.split(":", 1)
            self.targets[os.path.normcase(str(root / path)), name] = target
        # Code equality can ignore filenames. Keep each object alive while caching its identity.
        self.codes: dict[int, tuple[CodeType, str | None]] = {}
        self.union_ns = self.start = self.depth = 0
        self.depths: dict[str, int] = defaultdict(int)
        self.starts: dict[str, int] = {}
        self.times: dict[str, int] = defaultdict(int)
        self.shapes: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        self.samples: dict[str, int] = defaultdict(int)

    def enter(self, frame: FrameType, event: str, arg: object):
        if event != "call":
            return None
        code = frame.f_code
        identity = id(code)
        if identity not in self.codes:
            target = self.targets.get((os.path.normcase(code.co_filename), code.co_qualname))
            self.codes[identity] = code, target
        _, target = self.codes[identity]
        if target is None:
            return None
        frame.f_trace_lines = False
        if self.samples[target] < 16:
            self.samples[target] += 1
            values = frame.f_locals
            for name in code.co_varnames[: code.co_argcount + code.co_kwonlyargcount]:
                value = values[name]
                kind = type(value)
                # Do not call project-defined __len__, __repr__ or conversion methods.
                info = self.shapes[target].setdefault(name, {"type": kind.__name__})
                if info["type"] != kind.__name__:
                    info["type"] = "mixed"
                if kind in (list, bytes, tuple):
                    length = len(value)
                    info["min_length"] = min(info.get("min_length", length), length)
                    info["max_length"] = max(info.get("max_length", length), length)
        now = perf_counter_ns()
        if self.depth == 0:
            self.start = now
        if self.depths[target] == 0:
            self.starts[target] = now
        self.depth += 1
        self.depths[target] += 1
        return self.leave

    def leave(self, frame: FrameType, event: str, arg: object):
        if event == "return":
            now = perf_counter_ns()
            _, target = self.codes[id(frame.f_code)]
            assert target is not None
            self.depths[target] -= 1
            self.depth -= 1
            if self.depth == 0:
                self.union_ns += now - self.start
            if self.depths[target] == 0:
                self.times[target] += now - self.starts[target]
        return self.leave


def prepare_entry(
    mode: str, entry: str, args: list[str], orig_argv: list[str]
) -> Callable[[], object]:
    cwd = Path.cwd()
    if not sys.flags.safe_path:
        import_root = cwd if mode == "module" else (cwd / entry).resolve().parent
        sys.path[0] = str(import_root)
        # Imports needed by the instrumentation, such as json, must not shadow
        # a project module that the ordinary script or -m command would import.
        local = {
            p.stem if p.is_file() else p.name
            for p in import_root.iterdir()
            if p.suffix == ".py" or p.is_dir()
        }
        for name in list(sys.modules):
            origin = getattr(getattr(sys.modules[name], "__spec__", None), "origin", None)
            if name.partition(".")[0] in local and origin not in {"frozen", "built-in"}:
                sys.modules.pop(name)
    sys.argv[:] = [entry, *args]
    sys.orig_argv[:] = orig_argv
    if mode == "module":
        return partial(runpy.run_module, entry, run_name="__main__", alter_sys=True)
    # Execute the real script in a fresh __main__ namespace. Preserve argv[0] as typed
    # while __file__ and the source loader use an absolute path as in normal Python.
    file = str((cwd / entry).resolve())
    main = ModuleType("__main__")
    loader = importlib.machinery.SourceFileLoader("__main__", file)
    main.__file__, main.__loader__ = file, loader
    main.__dict__["__cached__"] = None
    sys.modules["__main__"] = main
    return partial(loader.exec_module, main)


def _local_file(filename: str, root: Path) -> str | None:
    if not os.path.isabs(filename):
        return None
    try:
        return Path(filename).relative_to(root).as_posix()
    except ValueError:
        return None


def collect(
    config: dict,
    profiler: cProfile.Profile,
    intervals: ActiveIntervals,
    wall_ns: int,
    reasons: set[str],
) -> dict:
    root = Path(config["root"])
    names = {}
    for entry in profiler.getstats():
        code = entry.code
        if not isinstance(code, str):
            names[code.co_filename, code.co_firstlineno, code.co_name] = code.co_qualname
    stats = pstats.Stats(profiler).stats  # type: ignore[attr-defined]
    functions = []
    native_io = []
    for key, (_, nc, own, cumulative, callers) in stats.items():
        filename, line, name = key
        if name in (
            "<built-in method _thread.start_new_thread>",
            "<built-in method _thread.start_joinable_thread>",
        ) or ("subprocess.py" in filename and name == "_execute_child"):
            reasons.add("concurrent or child-process work was observed")
        if filename == "~" and name == "<built-in method atexit.register>":
            reasons.add("workload registered a callback outside the entrypoint interval")
        if "asyncio" in Path(filename).parts and name in {"run_forever", "run_until_complete"}:
            reasons.add("asynchronous work may overlap the selected intervals")
        relative = _local_file(filename, root)
        if relative is not None:
            qualname = names.get(key, name)
            target = f"{relative}:{qualname}"
            edges = []
            for caller, metrics in callers.items():
                calling_file = _local_file(caller[0], root)
                if calling_file is not None:
                    caller_id = f"{calling_file}:{names.get(caller, caller[2])}"
                else:
                    caller_id = f"<runtime>:{names.get(caller, caller[2])}"
                edges.append({"caller": caller_id, "calls": metrics[1]})
            functions.append(
                {
                    "target": target,
                    "file": relative,
                    "qualname": qualname,
                    "line_start": line,
                    "line_end": config["ends"].get(target, line),
                    "calls": nc,
                    "self_seconds": own,
                    "cumulative_seconds": cumulative,
                    "callers": sorted(edges, key=lambda row: row["caller"]),
                    "argument_shapes": intervals.shapes.get(target, {}),
                    "sampled_calls": intervals.samples.get(target, 0),
                    "active_ns": intervals.times.get(target),
                }
            )
        elif filename == "~" and any(
            s in name.lower()
            for s in (
                "_hashlib.",
                "_io.",
                "time.sleep",
                "socket.",
                "openssl",
                "readinto",
                " of '_io.",
                "zlib.",
                "_bz2.",
                "_lzma.",
                "_blake2.",
            )
        ):
            project_calls = sum(
                metrics[1] for caller, metrics in callers.items()
                if _local_file(caller[0], root) is not None
            )
            native_io.append(
                {"name": name, "calls": nc, "project_calls": project_calls, "self_seconds": own}
            )
    return {
        "functions": sorted(functions, key=lambda row: (-row["self_seconds"], row["target"])),
        "native_io": sorted(native_io, key=lambda row: (-row["self_seconds"], row["name"])),
        "entry_wall_ns": wall_ns,
        "target_union_ns": intervals.union_ns,
        "interval_limitations": sorted(reasons),
        "python_version": sys.version.split()[0],
    }


def main() -> None:
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    result_path = Path(sys.argv[2])
    intervals = ActiveIntervals(Path(config["root"]), config["targets"])
    profiler = cProfile.Profile()
    reasons: set[str] = set()
    tracing_workload = False

    def audit(event: str, args: tuple) -> None:
        if event in {
            "subprocess.Popen",
            "os.system",
            "os.fork",
            "os.forkpty",
            "os.posix_spawn",
            "os.spawn",
            "_winapi.CreateProcess",
        }:
            reasons.add("concurrent or child-process work was observed")
        if tracing_workload and event in {"sys.settrace", "sys.setprofile"}:
            reasons.add("workload changed runtime instrumentation")

    sys.addaudithook(audit)
    trace = intervals.enter
    execute = prepare_entry(config["mode"], config["entry"], config["args"], config["orig_argv"])
    start = perf_counter_ns()
    profiler.enable()
    sys.settrace(trace)
    tracing_workload = True
    try:
        execute()
    finally:
        tracing_workload = False
        if sys.gettrace() != trace or intervals.depth:
            reasons.add("target interval instrumentation was interrupted")
        sys.settrace(None)
        profiler.disable()
        wall = perf_counter_ns() - start
        result = collect(config, profiler, intervals, wall, reasons)
        result_path.write_text(json.dumps(result, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
