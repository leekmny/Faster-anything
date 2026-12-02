import hashlib
import json
import os
import venv
from pathlib import Path

import pytest

from fasteranything.contracts.execution_models import WorkerItem
from fasteranything.contracts.tagged_codec import encode

GOLDEN = Path(__file__).resolve().parents[2] / "examples" / "golden"


@pytest.mark.parametrize("name,target,items,calls,expected", [
    ("01_floor_div_trap", "sum_half_floor", [WorkerItem(args=[[-3, 2]]),
                                             WorkerItem(args=[[True]])], 1, {"value": -1}),
    ("02_compute_kernel", "checksum", [WorkerItem(args=[encode(b""), 2]),
                                      WorkerItem(args=[encode(b"abc"), 3])],
     3, [1755023813, 781889989, 781840837]),
])
def test_golden_release_entrypoint_and_timed_dispatch(tmp_path, name, target, items, calls, expected):
    from fasteranything.ai import FixtureModelProvider
    from fasteranything.porting.pipeline import run_rust_candidate

    spec = {"project_path": str(GOLDEN / name), "targets": [target],
            "representative_inputs": ["input.json"]}
    if name == "01_floor_div_trap":
        # Choosing the project's interpreter must not require installing the app into it.
        project_env = tmp_path / "project-env"
        venv.EnvBuilder(with_pip=False).create(project_env)
        spec["interpreter"] = str(project_env / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    report = run_rust_candidate(
        spec, workspace=tmp_path / "측정 작업",
        provider=FixtureModelProvider(), worker_items=items, check_all_fallback=calls == 1,
    )
    if report.get("stage") == "toolchain" and report["status"] == "BLOCKED":
        pytest.skip("Rust build BLOCKED: " + str(report["reasons"]))
    assert report["status"] == "COMPLETED", (report["stage"], report["reasons"])
    assert report["fixture"] and report["outcome"] is None
    assert report["precheck"]["native_calls"] == calls and report["precheck"]["fallback_calls"] == 0
    assert report["worker"]["matched"] and report["worker"]["cases"] == len(items)
    assert report["precheck"]["loaded_binary_sha256"] == report["artifact"]["binary"]["sha256"]
    assert report["timed"]["matched"]
    stdout = (json.dumps(expected) + os.linesep).encode()
    assert report["timed"]["stdout_sha256"] == hashlib.sha256(stdout).hexdigest()
    if calls == 1:
        assert report["all_fallback"]["reason"] == "NO_NATIVE_CALLS"
        assert report["all_fallback"]["fallback_calls"] == 1
