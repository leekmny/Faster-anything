"""Private line protocol; stdout is reserved for progress independent of candidate logs."""

import builtins
import importlib.util
import json
import os
import sys
from pathlib import Path
from time import perf_counter_ns
from types import ModuleType


def _import_file(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError("unsupported worker module path")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _wire_codec(contracts: Path) -> ModuleType:
    # Existing clients can construct NumericArray themselves. Keep its class identity
    # if this exact implementation is already installed in the selected interpreter.
    app = importlib.util.find_spec("fasteranything")
    if app and app.origin and Path(app.origin).resolve() == contracts.parent / "__init__.py":
        try:
            return importlib.import_module("fasteranything.contracts.tagged_codec")
        except ImportError:
            pass
    return _import_file("_fa_worker_tagged_codec", contracts / "tagged_codec.py")


def _load_module(path: Path) -> ModuleType:
    # PyInit_* needs the extension's short name, and relative imports need its package.
    names = [] if path.name == "__init__.py" else [path.name.split(".")[0]]
    root = path.parent
    while root.is_relative_to(Path.cwd()) and (root / "__init__.py").is_file():
        names.insert(0, root.name)
        root = root.parent
    name = ".".join(names) or "__init__"
    sys.path.insert(0, str(root))
    if "." in name:
        importlib.import_module(name.rpartition(".")[0])
        existing = sys.modules.get(name)
        if existing is not None and getattr(existing, "__file__", None) == str(path):
            return existing
    return _import_file(name, path)


def main() -> int:
    # This process owns every native handle until it exits. Children have a different PID.
    setattr(builtins, "_fasteranything_worker_pid", os.getpid())
    channel = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    contracts = Path(__file__).resolve().parents[1] / "contracts"
    canonical = _import_file("_fa_worker_canonical", contracts / "canonical.py")
    codec = _wire_codec(contracts)
    # The supervising service validates the request and all returned progress records.
    request = canonical.load_strict_json(sys.stdin.buffer.read())
    remaining = request["output_limit_bytes"]

    def record(event: dict[str, object]) -> None:
        nonlocal remaining
        line = json.dumps(event, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        if len(line) > remaining:
            raise ValueError("worker result exceeded the output budget")
        remaining -= len(line)
        channel.write(line)

    module = _load_module(Path(sys.argv[1]).resolve())
    call = getattr(module, request["function"])
    for index, item in enumerate(request["items"]):
        args = [codec.decode(arg) for arg in item["args"]]
        kwargs = {key: codec.decode(value) for key, value in item["kwargs"].items()}
        record({"start": index})
        start = perf_counter_ns()
        try:
            value = call(*args, **kwargs)
        except Exception as exc:
            elapsed = perf_counter_ns() - start
            result = {"status": "RAISED", "value": None, "exception_type": type(exc).__qualname__,
                      "elapsed_ns": elapsed}
        else:
            elapsed = perf_counter_ns() - start
            result = {"status": "RETURNED", "value": codec.encode(value), "exception_type": None,
                      "elapsed_ns": elapsed}
        record({"index": index, "result": result})
    record({"done": len(request["items"])})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
