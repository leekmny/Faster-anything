import hashlib
import json
from pathlib import Path
import shutil
import sys

import pytest

from fasteranything.contracts.execution_models import ExecutionResult
from fasteranything.core.adapters import CLIAdapter, PythonAdapter
from fasteranything.execution import LocalExecutionService


FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "contracts"


@pytest.fixture
def workspace(tmp_path):
    shutil.copytree(FIXTURES / "workspace", tmp_path, dirs_exist_ok=True)
    shutil.copyfile(FIXTURES / "static.request.json", tmp_path / "request.json")
    return tmp_path


class FixtureRunner:
    def __init__(self, workspace, body=None, code=0, status="COMPLETED"):
        self.workspace = workspace
        self.body = body
        self.code = code
        self.status = status
        self.calls = 0

    def run_process(self, request):
        self.calls += 1
        assert request.argv[:4] == [sys.executable, "-I", "-m", "fasteranything.static"]
        if self.body is not None:
            response_path = self.workspace / request.argv[request.argv.index("--response") + 1]
            response_path.write_bytes(self.body)
        return ExecutionResult(status=self.status, returncode=self.code, elapsed_ms=1,
                               stdout=b"ignored stdout", stderr=b"ignored stderr")


def configured(workspace, runner, monkeypatch):
    adapter = CLIAdapter("static", workspace, runner, expected_fixture=True)
    monkeypatch.setattr(adapter, "capability", lambda: "READY")
    return adapter


@pytest.mark.parametrize("module_id", ["static", "dynamic", "benchmarks"])
def test_uninstalled_module_is_not_ready(workspace, module_id, monkeypatch):
    # Independent of whether a team has added its executable in a later commit.
    monkeypatch.setattr("fasteranything.core.adapters.find_spec", lambda name: None)
    result = CLIAdapter(module_id, workspace, FixtureRunner(workspace)).invoke("request.json", "out.json")
    assert (result.capability, result.exit_code, result.response) == ("NOT_CONFIGURED", 1, None)


@pytest.mark.parametrize(("code", "status", "expected"), [
    (1, "COMPLETED", 1), (2, "COMPLETED", 2), (3, "COMPLETED", 3), (4, "COMPLETED", 4),
    (15, "COMPLETED", 1), (None, "TIMEOUT", 4), (None, "CANCELLED", 4), (None, "ERROR", 1),
])
def test_exit_codes_ignore_existing_and_failed_output(workspace, monkeypatch, code, status, expected):
    fixture = (FIXTURES / "static.response.json").read_bytes()
    (workspace / "out.json").write_bytes(b"previous run")
    adapter = configured(workspace, FixtureRunner(workspace, fixture, code, status), monkeypatch)
    result = adapter.invoke("request.json", "out.json")
    assert result.exit_code == expected
    assert result.response is None
    assert (workspace / "out.json").read_bytes() == b"previous run"


@pytest.mark.parametrize(("name", "data", "expected"), [
    ("../outside", None, 3), ("request.json", b'{"x":0,"x":1}', 2), ("request.json", b'{}', 2),
])
def test_rejected_inputs_never_execute(workspace, monkeypatch, name, data, expected):
    if data is not None:
        (workspace / name).write_bytes(data)
    runner = FixtureRunner(workspace)
    result = configured(workspace, runner, monkeypatch).invoke(name, "out.json")
    assert result.exit_code == expected and runner.calls == 0


@pytest.mark.parametrize(("name", "expected"), [
    ("absent", 1), ("negative/duplicate.json", 2), ("negative/swapped.response.json", 3),
])
def test_invalid_responses_are_not_published(workspace, monkeypatch, name, expected):
    body = None if name == "absent" else (FIXTURES / name).read_bytes()
    adapter = configured(workspace, FixtureRunner(workspace, body), monkeypatch)
    result = adapter.invoke("request.json", "out.json")
    assert result.exit_code == expected
    assert not (workspace / "out.json").exists()


def test_cache_cannot_reuse_modified_evidence(workspace, monkeypatch):
    payload = json.loads((FIXTURES / "static.response.json").read_bytes())
    payload["cache_info"] = {"reused": True, "original_run_at": "2026-01-01T00:00:00Z",
                             "original_evidence": [{"path": "baseline/main.py", "sha256": "0" * 64}]}
    adapter = configured(workspace, FixtureRunner(workspace, json.dumps(payload).encode()), monkeypatch)
    assert adapter.invoke("request.json", "out.json").exit_code == 3
    assert not (workspace / "out.json").exists()


def test_response_cannot_overwrite_hashed_input(workspace, monkeypatch):
    source = workspace / "baseline/main.py"
    original = source.read_bytes()
    runner = FixtureRunner(workspace)
    result = configured(workspace, runner, monkeypatch).invoke("request.json", "baseline/main.py")
    assert result.exit_code == 3 and runner.calls == 0
    assert source.read_bytes() == original


def test_response_published_from_real_child(workspace, monkeypatch):
    fixture = (FIXTURES / "static.response.json").read_bytes()
    (workspace / "fixture.json").write_bytes(fixture)
    # The team CLI is a synthetic child. The service supervises it using the real host backend.
    script = workspace / "module.py"
    script.write_text(
        "import argparse, json, os, pathlib\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--request', type=pathlib.Path, required=True)\n"
        "p.add_argument('--response', type=pathlib.Path, required=True)\n"
        "a = p.parse_args()\n"
        "assert json.loads(a.request.read_bytes())['candidate_id']\n"
        "temp = a.response.with_suffix('.tmp')\n"
        "temp.write_bytes(pathlib.Path('fixture.json').read_bytes())\n"
        "os.replace(temp, a.response)\n",
        encoding="utf-8",
    )

    class IsolatedFixtureCLI(LocalExecutionService):
        def run_process(self, request):
            assert request.argv[:4] == [sys.executable, "-I", "-m", "fasteranything.static"]
            argv = [sys.executable, "-I", "module.py", *request.argv[4:]]
            return super().run_process(request.model_copy(update={"argv": argv}))

    adapter = configured(workspace, IsolatedFixtureCLI(workspace), monkeypatch)
    (workspace / "out.json").write_bytes(b"previous run")
    result = adapter.invoke("request.json", "out.json")
    assert result.exit_code == 0 and result.capability == "FIXTURE_ONLY"
    assert result.response.fixture and not result.response.is_live_success
    assert (workspace / "out.json").read_bytes() == fixture
    assert not list(workspace.glob(".fa-call-*"))


@pytest.mark.parametrize(("error", "code"), [
    (RuntimeError(), 1), (ValueError(), 2), (TimeoutError(), 4), (InterruptedError(), 4),
])
def test_direct_module_errors_do_not_publish(workspace, error, code):
    def handler(request, **kwargs):
        raise error

    result = PythonAdapter("static", workspace, LocalExecutionService(workspace), handler=handler).invoke(
        "request.json", "response.json")
    assert result.exit_code == code and not (workspace / "response.json").exists()


@pytest.mark.parametrize(("expected", "actual"), [(False, True), (True, False)])
def test_direct_fixture_must_match_both_directions(workspace, expected, actual):
    def handler(request, **kwargs):
        result = json.loads((FIXTURES / "static.response.json").read_bytes())
        result["fixture"] = actual
        return result

    adapter = PythonAdapter("static", workspace, LocalExecutionService(workspace),
                            handler=handler, expected_fixture=expected)
    assert adapter.invoke("request.json", "out.json").exit_code == 3
    assert not (workspace / "out.json").exists()


def test_direct_live_reply_with_wrong_job_is_rejected(workspace):
    def handler(request, **kwargs):
        result = json.loads((FIXTURES / "static.response.json").read_bytes())
        result.update(fixture=False, job_id="another-job")
        return result

    adapter = PythonAdapter("static", workspace, LocalExecutionService(workspace), handler=handler)
    assert adapter.invoke("request.json", "out.json").exit_code == 3


@pytest.mark.parametrize(("claim", "measured", "expected"), [(0.01, 0.01, 0), (1.0, 0.01, 3)])
def test_static_similarity_binds_measurement_without_setting_gate(workspace, claim, measured, expected):
    def handler(request, **kwargs):
        result = json.loads((FIXTURES / "static.response.json").read_bytes())
        result["fixture"] = False
        receipt = json.dumps({"method": "synthetic syntax comparison",
                              "source_manifest_sha256": request.source_manifest_sha256,
                              "artifact_sha256": result["payload"]["artifact_sha256"],
                              "structural_similarity": measured}).encode()
        (workspace / "similarity.json").write_bytes(receipt)
        evidence = {"path": "similarity.json", "sha256": hashlib.sha256(receipt).hexdigest()}
        result["artifacts"].append(evidence)
        result["payload"].update(structural_similarity=claim, similarity_evidence=evidence)
        return result

    adapter = PythonAdapter("static", workspace, LocalExecutionService(workspace), handler=handler)
    answer = adapter.invoke("request.json", "out.json")
    assert answer.exit_code == expected
    if expected == 0:
        assert answer.response.status == "PASS"
