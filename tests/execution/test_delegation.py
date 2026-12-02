import hashlib
import json
import shutil
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from textwrap import dedent

from fasteranything.contracts.execution_models import ExecutionRequest, WorkerBatchRequest
from fasteranything.core.adapters import CLIAdapter
from fasteranything.execution import LocalExecutionService


def test_delegated_cli_can_measure_inside_exclusive_slot(tmp_path):
    (tmp_path / "wrapped.py").write_text("def add(a, b): return a + b\n")
    module_cli = dedent("""
        from pathlib import Path
        from fasteranything.execution import LocalExecutionService
        from fasteranything.contracts.execution_models import WorkerBatchRequest
        service = LocalExecutionService(Path.cwd())
        request = WorkerBatchRequest(module_path="wrapped.py", function="add",
                                     items=[{"args": [2, 3]}], timeout_ms=2000)
        with service.acquire_exclusive_benchmark_slot("benchmark"):
            item = service.run_worker_batch(request).items[0]
        print(item.status, item.value)
    """)
    service = LocalExecutionService(tmp_path)
    request = ExecutionRequest(
        argv=[sys.executable, "-I", "-c", module_cli], timeout_ms=5000, delegates_execution=True
    )
    with service.acquire_exclusive_benchmark_slot("job"):
        result = service.run_process(request)
    assert result.status == "COMPLETED" and result.returncode == 0, result
    assert result.stdout.strip() == b"RETURNED 5"


def test_worker_imports_sibling_and_package_initializer(tmp_path):
    package = tmp_path / "candidate"
    package.mkdir()
    (package / "__init__.py").write_text("offset = 4\n")
    (package / "helper.py").write_text("base = 2\n")
    (package / "wrapper.py").write_text(
        "from . import offset\nfrom .helper import base\ndef calculate(x): return base*x+offset\n"
    )
    result = LocalExecutionService(tmp_path).run_worker_batch(
        WorkerBatchRequest(
            module_path="candidate/wrapper.py", function="calculate", items=[{"args": [3]}]
        )
    )
    assert result.status == "COMPLETED", result.process
    assert result.items[0].value == 10


def test_cancelling_module_cli_reaps_nested_child(tmp_path):
    (tmp_path / "serve.py").write_text(
        dedent("""
        from pathlib import Path
        import socket, time
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            Path("port.tmp").write_text(str(sock.getsockname()[1]))
            Path("port.tmp").replace("port")
            time.sleep(10)
    """)
    )
    cli = dedent("""
        import sys
        from pathlib import Path
        from fasteranything.execution import LocalExecutionService
        from fasteranything.contracts.execution_models import ExecutionRequest
        LocalExecutionService(Path.cwd()).run_process(ExecutionRequest(
            argv=[sys.executable, "-I", "serve.py"]))
    """)
    service = LocalExecutionService(tmp_path)
    request = ExecutionRequest(
        argv=[sys.executable, "-I", "-c", cli],
        cancel_token="module",
        timeout_ms=15000,
        delegates_execution=True,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(service.run_process, request)
        try:
            deadline = time.monotonic() + 6
            while not (tmp_path / "port").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            port = int((tmp_path / "port").read_text())
        finally:
            service.cancel("module")
        assert running.result(timeout=5).status == "CANCELLED"
    with socket.socket() as probe:
        probe.settimeout(0.5)
        assert probe.connect_ex(("127.0.0.1", port)) != 0


def test_adapter_checks_evidence_after_delegated_module_call(tmp_path, monkeypatch):
    fixtures = Path(__file__).resolve().parents[2] / "fixtures/contracts"
    shutil.copytree(fixtures / "workspace", tmp_path, dirs_exist_ok=True)
    shutil.copyfile(fixtures / "static.request.json", tmp_path / "request.json")
    response = json.loads((fixtures / "static.response.json").read_bytes())
    evidence = {"path": "evidence", "sha256": hashlib.sha256(b"ok").hexdigest()}
    response["artifacts"] = [evidence]
    (tmp_path / "template.json").write_text(json.dumps(response))
    (tmp_path / "evidence").write_bytes(b"ok")
    (tmp_path / "sample.py").write_text("def work(): return 42\n")
    module_cli = dedent("""
        import sys
        from pathlib import Path
        from fasteranything.execution import LocalExecutionService
        from fasteranything.contracts.execution_models import WorkerBatchRequest
        result = LocalExecutionService(Path.cwd()).run_worker_batch(WorkerBatchRequest(
            module_path="sample.py", function="work", items=[{}], timeout_ms=2500))
        if result.items[0].value != 42:
            sys.exit(1)
        Path(sys.argv[sys.argv.index("--response") + 1]).write_bytes(Path("template.json").read_bytes())
    """)

    class FixtureModuleExecutor(LocalExecutionService):
        def run_process(self, request):
            # Substitute the team-owned CLI entry point only. The OS process, nested
            # worker, protocol validation, and file publication all run normally.
            argv = [sys.executable, "-I", "-c", module_cli, *request.argv[4:]]
            return super().run_process(request.model_copy(update={"argv": argv}))

    adapter = CLIAdapter("static", tmp_path, FixtureModuleExecutor(tmp_path), expected_fixture=True)
    monkeypatch.setattr(adapter, "capability", lambda: "FIXTURE_ONLY")
    first = adapter.invoke("request.json", "response.json", timeout_ms=8000)
    assert first.exit_code == 0, first
    assert first.capability == "FIXTURE_ONLY" and (tmp_path / "response.json").is_file()
    (tmp_path / "evidence").write_bytes(b"changed")
    second = adapter.invoke("request.json", "other.json", timeout_ms=8000)
    assert second.exit_code == 3, second
    assert not (tmp_path / "other.json").exists()

    (tmp_path / "evidence").write_bytes(b"ok")
    response["cache_info"] = {
        "reused": True,
        "original_run_at": "2026-01-01T00:00:00Z",
        "original_evidence": [evidence],
    }
    (tmp_path / "template.json").write_text(json.dumps(response))
    external = adapter.invoke("request.json", "cached.json", timeout_ms=8000)
    assert external.exit_code == 3, external
    assert not (tmp_path / "cached.json").exists()
