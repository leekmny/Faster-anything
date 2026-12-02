import json
import sys
from pathlib import Path
import pytest

from fasteranything import doctor
from fasteranything.cli import main
from fasteranything.contracts.envelopes import validate_request
from fasteranything.contracts.models import BuildResult
from fasteranything.contracts.canonical import load_strict_json

ROOT = Path(__file__).resolve().parents[2]


def test_tool_only_capabilities_never_invoke_codex(monkeypatch):
    def probe(argv, pattern):
        assert argv[0] != "codex"
        return None

    monkeypatch.setattr(doctor, "_probe", probe)
    _, capabilities = doctor.inspect_tools(include_provider=False)
    assert capabilities["Codex CLI/auth"] == "NOT_CONFIGURED"


def test_stage1_hash_survives_stage2_provenance_extension():
    data = load_strict_json((ROOT / "fixtures/contracts/prepare.request.json").read_bytes())
    parsed = validate_request("benchmarks", data)
    assert validate_request("benchmarks", parsed) == parsed
    assert parsed.model_dump(mode="json") == data
    result = BuildResult(candidate_id="test", exit_code=1, diagnostics=["missing cargo"],
                         artifacts=[], status="BLOCKED")
    assert result.model_dump(mode="json")["status"] == "BLOCKED"


def test_profile_command_and_application_service_return_real_analysis(tmp_path, monkeypatch, capsys):
    from fasteranything.core.local import LocalApplicationService

    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("def square(x: int) -> int:\n    return x*x\nprint(square(7))\n")
    spec = {"project_path": str(project), "entrypoint": "main.py", "targets": ["square"],
            "argv": [sys.executable, "main.py"]}
    monkeypatch.setattr(doctor, "_probe", lambda argv, pattern: None)
    reply = LocalApplicationService(state_dir=tmp_path / "jobs").analyze_project(spec)
    assert reply["fixture"] is False
    data = reply["data"]
    assert data["project_manifest"]["entrypoint"] == "main.py"
    assert any(row["qualname"] == "square" for row in data["selections"])
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(spec))
    assert main(["profile", "--spec", str(spec_file)]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["analysis_key"] == data["analysis_key"]


def test_unknown_job_does_not_create_or_start_an_experiment(tmp_path):
    from fasteranything.core.local import LocalApplicationService
    from fasteranything.core.service import ApplicationService

    service = LocalApplicationService(state_dir=tmp_path)
    assert isinstance(service, ApplicationService)
    with pytest.raises(KeyError, match="unknown job"):
        service.start_job("missing")
    assert service.list_jobs()["data"]["jobs"] == []


def test_profile_requires_completed_profiler_evidence(tmp_path, monkeypatch, capsys):
    (tmp_path / "main.py").write_text("import os\nos._exit(0)\n")
    monkeypatch.setattr(doctor, "_probe", lambda argv, pattern: None)
    assert main(["profile", str(tmp_path)]) == 1
    run = json.loads(capsys.readouterr().out)["data"]["profile"]["execution"]
    assert run["returncode"] == 0 and not run["evidence_complete"]
