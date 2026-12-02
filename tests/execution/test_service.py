import socket
import subprocess
import sys
import time
import venv
from concurrent.futures import ThreadPoolExecutor

import pytest

from fasteranything.contracts.execution_models import ExecutionRequest, WorkerBatchRequest
from fasteranything.execution import LocalExecutionService, resolve_workspace_path


def test_bytes_environment_manifest_and_bounded_output(tmp_path, monkeypatch):
    service = LocalExecutionService(tmp_path)
    monkeypatch.setenv("FA_TEST_SECRET", "test-only")
    body = bytes(range(256))
    code = (
        "import os,sys,pathlib; "
        "assert 'FA_TEST_SECRET' not in os.environ; "
        "data=sys.stdin.buffer.read(); pathlib.Path('copy').write_bytes(data); "
        "sys.stdout.buffer.write(data*1000); sys.stderr.write('ok')"
    )
    result = service.run_process(
        ExecutionRequest(
            argv=[sys.executable, "-c", code],
            stdin=body,
            output_limit_bytes=40,
            capture_manifest=True,
        )
    )
    assert result.status == "COMPLETED" and result.returncode == 0
    assert result.stdout == body[:40] and result.stdout_truncated
    assert result.stderr == b"ok" and not result.stderr_truncated
    assert (tmp_path / "copy").read_bytes() == body
    assert result.before_manifest == {} and set(result.after_manifest) == {"copy"}
    with pytest.raises(ValueError):
        service.run_process(ExecutionRequest(argv=[sys.executable], env={"GH_TOKEN": "test-only"}))


@pytest.mark.parametrize(
    "path",
    [
        "../outside",
        "/root",
        "C:relative",
        "a/../b",
        r"dir\..\out",
        "candidate.dll:stream",
        "NUL",
        r"\\server\share\tool",
        "//server/share/tool",
    ],
)
def test_path_rejection(tmp_path, path):
    with pytest.raises(ValueError):
        resolve_workspace_path(tmp_path, path)


def test_linked_directory_cannot_escape(tmp_path):
    root, outside = tmp_path / "work", tmp_path / "out"
    root.mkdir()
    outside.mkdir()
    link = root / "linked"
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        resolve_workspace_path(root, "linked/data")
    with pytest.raises(ValueError):
        LocalExecutionService(root).run_worker_batch(
            WorkerBatchRequest(module_path="linked/input.py", function="f", items=[{}])
        )


def test_worker_timing_and_error_and_fresh_process(tmp_path):
    (tmp_path / "sample.py").write_text(
        "counter = 0\n"
        "def operation(blob, divisor=1):\n"
        "    global counter\n"
        "    counter += 1\n"
        "    print('wrapper output')\n"
        "    return (counter // divisor, blob + b'!')\n"
    )
    blob = {"__fa_type__": "bytes", "encoding": "base64", "value": "YQ=="}
    request = WorkerBatchRequest(
        module_path="sample.py",
        function="operation",
        items=[{"args": [blob]}, {"args": [blob], "kwargs": {"divisor": 0}}],
    )
    service = LocalExecutionService(tmp_path)
    for _ in range(2):
        result = service.run_worker_batch(request)
        assert result.status == "COMPLETED", result.process
        first, second = result.items
        assert first.value == {
            "__fa_type__": "tuple",
            "items": [1, {"__fa_type__": "bytes", "encoding": "base64", "value": "YSE="}],
        }
        assert first.elapsed_ns >= 0 and second.elapsed_ns >= 0
        assert second.status == "RAISED" and second.exception_type == "ZeroDivisionError"
        assert b"wrapper output" in result.process.stderr


def test_worker_uses_registered_venv_without_app_packages(tmp_path):
    project_env = tmp_path / "project-env"
    venv.EnvBuilder(with_pip=False).create(project_env)
    executable = project_env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    (tmp_path / "selected.py").write_text(
        "import importlib.util, sys, sysconfig\n"
        "def observe(value):\n"
        "    assert importlib.util.find_spec('fasteranything') is None\n"
        "    assert importlib.util.find_spec('pydantic') is None\n"
        "    assert sysconfig.get_path('purelib') in sys.path\n"
        "    assert type(value) is tuple and type(value[0]) is bytes\n"
        "    return [sys.prefix, value]\n",
        encoding="utf-8",
    )
    value = {"__fa_type__": "tuple", "items": [
        {"__fa_type__": "bytes", "encoding": "base64", "value": "AP8="},
        {"__fa_type__": "bigint", "value": "99999999999999999999999"},
        {"__fa_type__": "float", "value": "-0.0"},
    ]}
    result = LocalExecutionService(tmp_path, worker_python=str(executable)).run_worker_batch(
        WorkerBatchRequest(module_path="selected.py", function="observe", items=[{"args": [value]}])
    )
    assert result.status == "COMPLETED", result.process.stderr
    item, = result.items
    assert item.status == "RETURNED" and item.value == [str(project_env), value]
    assert item.elapsed_ns is not None and item.elapsed_ns >= 0


def test_installed_client_can_return_its_numeric_array(tmp_path):
    (tmp_path / "array_client.py").write_text(
        "from fasteranything.contracts.tagged_codec import NumericArray\n"
        "def matrix(): return NumericArray('int8', (1, 2), b'\\x01\\x02')\n",
        encoding="utf-8",
    )
    result = LocalExecutionService(tmp_path).run_worker_batch(
        WorkerBatchRequest(module_path="array_client.py", function="matrix", items=[{}])
    )
    assert result.status == "COMPLETED", result.process.stderr
    assert result.items[0].value == {
        "__fa_type__": "array", "dtype": "int8", "shape": [1, 2], "data_b64": "AQI=",
    }


@pytest.mark.parametrize("cause", ["CANCELLED", "ERROR", "TIMEOUT"])
def test_worker_tree_reaping_and_partial_results(tmp_path, cause):
    # The live grandchild listens on loopback, so even an orphaned grandchild is detectable.
    (tmp_path / "grandchild.py").write_text(
        "import socket, pathlib, time\n"
        "s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(1)\n"
        "pathlib.Path('port.tmp').write_text(str(s.getsockname()[1]))\n"
        "pathlib.Path('port.tmp').replace('port'); time.sleep(45)\n"
    )
    (tmp_path / "wrapper.py").write_text(
        "import os, pathlib, subprocess, sys, time\n"
        "def work(action):\n"
        "    if action == 'ok': return 42\n"
        "    subprocess.Popen([sys.executable, 'grandchild.py'])\n"
        "    while not pathlib.Path('port').exists(): time.sleep(.01)\n"
        "    if action == 'ERROR': os._exit(17)\n"
        "    time.sleep(45)\n"
    )
    service = LocalExecutionService(tmp_path)
    request = WorkerBatchRequest(
        module_path="wrapper.py",
        function="work",
        items=[{"args": ["ok"]}, {"args": [cause]}, {"args": ["ok"]}],
        timeout_ms=5000 if cause == "TIMEOUT" else 20000,
        cancel_token="candidate",
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.run_worker_batch, request)
        if cause == "CANCELLED":
            end = time.monotonic() + 15
            while not (tmp_path / "port").exists() and time.monotonic() < end and not future.done():
                time.sleep(0.02)
            service.cancel("candidate")
        result = future.result(timeout=22)
    assert result.status == cause, result.process
    assert [item.status for item in result.items] == ["RETURNED", "INTERRUPTED", "NOT_RUN"]
    port = int((tmp_path / "port").read_text())
    with socket.socket() as probe:
        probe.settimeout(0.5)
        assert probe.connect_ex(("127.0.0.1", port)) != 0


def test_benchmark_slot_blocks_other_work_and_supports_nested_calls(tmp_path):
    service = LocalExecutionService(tmp_path)
    other = LocalExecutionService(tmp_path)
    request = ExecutionRequest(argv=[sys.executable, "-c", "print('ran')"])
    with ThreadPoolExecutor(max_workers=1) as pool:
        with service.acquire_exclusive_benchmark_slot("job"):
            assert service.run_process(request).stdout.strip() == b"ran"

            def attempt():
                return other.run_process(request.model_copy(update={"timeout_ms": 100}))

            assert pool.submit(attempt).result(timeout=4).status == "TIMEOUT"
            # A second Python host sees the same slot as the parent service.
            peer = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "from pathlib import Path; import sys; "
                    "from fasteranything.execution import LocalExecutionService; "
                    "from fasteranything.contracts.execution_models import ExecutionRequest; "
                    "print(LocalExecutionService(Path.cwd()).run_process("
                    "ExecutionRequest(argv=[sys.executable,'-V'], timeout_ms=100)).status)",
                ],
                cwd=tmp_path,
                capture_output=True,
                check=True,
                timeout=10,
            )
            assert peer.stdout.strip() == b"TIMEOUT"
        assert other.run_process(request).status == "COMPLETED"


def test_nonzero_code_is_preserved(tmp_path):
    result = LocalExecutionService(tmp_path).run_process(
        ExecutionRequest(argv=[sys.executable, "-c", "raise SystemExit(3)"])
    )
    assert result.status == "COMPLETED" and result.returncode == 3


def test_missing_executable_is_a_launch_error(tmp_path):
    result = LocalExecutionService(tmp_path).run_process(
        ExecutionRequest(argv=[str(tmp_path / "does-not-exist")])
    )
    assert result.status == "ERROR" and result.returncode is None
