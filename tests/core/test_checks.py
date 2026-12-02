import contextlib
import json
from pathlib import Path
import shutil

import pytest

from fasteranything.contracts import BenchmarkResult, CandidateArtifact, SemanticContract, SourceSnapshot
from fasteranything.contracts.canonical import IntegrityError
from fasteranything.core.checks import CheckError, ModuleChecks
from fasteranything.execution import LocalExecutionService

CORPUS = Path(__file__).resolve().parents[2] / "fixtures/contracts"


def setup_checks(tmp_path, case="improved"):
    shutil.copytree(CORPUS / "workspace", tmp_path, dirs_exist_ok=True)
    payload = json.loads((CORPUS / "static.request.json").read_bytes())["payload"]

    class Execution(LocalExecutionService):
        slots = 0

        @contextlib.contextmanager
        def acquire_exclusive_benchmark_slot(self, job_id):
            self.slots += 1
            yield

    checks = ModuleChecks(tmp_path, Execution(tmp_path), job_id="job", scope="sum_half_floor",
                          source=SourceSnapshot.model_validate(payload["source_manifest"]),
                          contract=SemanticContract.model_validate(payload["semantic_contract"]),
                          fixture=True, fixture_case=case)
    return checks, CandidateArtifact.model_validate(payload["artifact"])


def test_complete_synthetic_path_and_public_cache(tmp_path):
    checks, artifact = setup_checks(tmp_path)
    original = checks.static(artifact)
    reused = checks.static(artifact)
    assert original.response.fixture and not original.response.cache_info.reused
    assert reused.request.request_id != original.request.request_id
    assert reused.response.cache_info.reused
    assert original.response_file in reused.response.cache_info.original_evidence
    public = checks.dynamic(artifact, reused)
    repeated = checks.dynamic(artifact, reused)
    assert public.prepared.response.status == "INDETERMINATE"
    assert public.response.status == "PASS" and repeated.response.cache_info.reused
    selected = checks.benchmark([artifact], phase="selection")
    assert not selected.response.cache_info.reused
    assert selected.prepared.response.payload["benchmark_plan_sha256"] == selected.request.benchmark_plan_sha256
    independent = checks.dynamic(artifact, original, phase="final_confirmation")
    again = checks.dynamic(artifact, original, phase="final_confirmation")
    assert not independent.response.cache_info.reused and not again.response.cache_info.reused
    assert independent.request.test_plan_sha256 != public.request.test_plan_sha256
    confirmed = checks.benchmark([artifact], phase="final_confirmation")
    assert selected.request.benchmark_plan_sha256 != confirmed.request.benchmark_plan_sha256
    assert checks.execution.slots == 2
    data = BenchmarkResult.model_validate(confirmed.response.payload)
    assert data.metrics[artifact.candidate_id].workload_ci95 == (1.12, 1.20)


def test_wrong_candidate_never_benchmarked(tmp_path):
    checks, artifact = setup_checks(tmp_path, "dynamic_mismatch")
    dyn = checks.dynamic(artifact, checks.static(artifact))
    assert dyn.response.status == "FAIL"
    with pytest.raises(IntegrityError):
        checks.benchmark([artifact], phase="selection")


def test_recheck_files_on_cache_hit(tmp_path):
    checks, artifact = setup_checks(tmp_path)
    checks.static(artifact)
    (tmp_path / artifact.wrapper.path).write_text("changed", encoding="utf-8")
    with pytest.raises((IntegrityError, CheckError)):
        checks.static(artifact)


def test_restart_registers_only_preserved_exchanges(tmp_path):
    first, artifact = setup_checks(tmp_path)
    static = first.static(artifact)
    public = first.dynamic(artifact, static)
    selection = first.benchmark([artifact], phase="selection")
    independent = first.dynamic(artifact, static, phase="final_confirmation")
    second, _ = setup_checks(tmp_path)
    second.register_correctness(static, public)
    second.register_selection(selection)
    second.register_correctness(static, independent)
    assert second.benchmark([artifact], phase="final_confirmation").response.status == "COMPLETED"
    (tmp_path / public.response_file.path).write_text("{}", encoding="utf-8")
    with pytest.raises(IntegrityError, match="stored exchange bytes changed"):
        second.benchmark([artifact], phase="selection")


def test_final_behavior_failure_does_not_authorize_final_measurement(tmp_path):
    checks, artifact = setup_checks(tmp_path, "final_mismatch")
    static = checks.static(artifact)
    checks.dynamic(artifact, static)
    checks.benchmark([artifact], phase="selection")
    assert checks.dynamic(artifact, static, phase="final_confirmation").response.status == "FAIL"
    with pytest.raises(IntegrityError):
        checks.benchmark([artifact], phase="final_confirmation")


def test_static_failure_never_reaches_dynamic(tmp_path):
    checks, artifact = setup_checks(tmp_path, "static_fail")
    static = checks.static(artifact)
    assert static.response.status == "FAIL"
    with pytest.raises(ValueError):
        checks.dynamic(artifact, static)
    assert len(list((tmp_path / "exchanges").glob("*/request.json"))) == 1


def test_module_version_and_complete_plan_control_cache(tmp_path, monkeypatch):
    checks, artifact = setup_checks(tmp_path)
    first = checks.static(artifact)
    assert checks.static(artifact).response.cache_info.reused
    monkeypatch.setattr(checks.adapters["static"], "deterministic_version", lambda: "changed")
    assert not checks.static(artifact).response.cache_info.reused
    # Scope, source, plan, candidate, wrapper, and toolchain are all contained in
    # the request. A changed semantic contract is enough to invalidate it.
    monkeypatch.setattr(checks.adapters["static"], "deterministic_version", lambda: first.response.module_version)
    checks.contract = checks.contract.model_copy(update={"mutation_policy": "new policy"})
    assert not checks.static(artifact).response.cache_info.reused


def test_experiment_digest_is_checked_on_each_call(tmp_path):
    import hashlib

    from fasteranything.contracts.models import FileDigest

    checks, artifact = setup_checks(tmp_path)
    recipe = tmp_path / "recipe.json"
    recipe.write_bytes(b'{"selection":"public","final_confirmation":"holdout"}')
    checks.experiment = FileDigest(path="recipe.json", sha256=hashlib.sha256(recipe.read_bytes()).hexdigest())
    static = checks.static(artifact)
    assert static.request.payload["experiment"] == checks.experiment.model_dump(mode="json")
    recipe.write_bytes(b"{}")
    with pytest.raises(IntegrityError):
        checks.dynamic(artifact, static)


@pytest.mark.parametrize(("case", "expected", "sufficient"), [
    ("baseline_retained", (1.01, 1.07), True), ("inconclusive", (1.02, 1.22), True),
    ("insufficient_samples", None, False),
])
def test_fixture_statistics_remain_module_data(tmp_path, case, expected, sufficient):
    checks, artifact = setup_checks(tmp_path, case)
    static = checks.static(artifact)
    checks.dynamic(artifact, static)
    selection = checks.benchmark([artifact], phase="selection")
    checks.dynamic(artifact, static, phase="final_confirmation")
    final = checks.benchmark([artifact], phase="final_confirmation")
    data = BenchmarkResult.model_validate(final.response.payload)
    row = data.metrics[artifact.candidate_id]
    assert final.response.fixture and row.sufficient_samples == sufficient
    assert row.workload_ci95 == expected and data.environment_fingerprint
    assert final.request.target_set_sha256 == selection.request.target_set_sha256


def test_benchmark_rejects_unplanned_metrics_and_changed_plan(tmp_path):
    from fasteranything.contracts import validate_response

    checks, artifact = setup_checks(tmp_path)
    checks.dynamic(artifact, checks.static(artifact))
    selected = checks.benchmark([artifact], phase="selection")
    for change in ("target", "fingerprint", "sample", "foreign_pc", "missing_sample_pc", "cache"):
        data = selected.response.model_dump(mode="json")
        if change == "target":
            del data["payload"]["metrics"][artifact.candidate_id]
        elif change == "fingerprint":
            del data["payload"]["environment_fingerprint"]
        elif change == "sample":
            data["payload"]["samples"][0]["benchmark_plan_sha256"] = "0" * 64
        elif change == "foreign_pc":
            data["payload"]["samples"][0]["environment_fingerprint"] = "a" * 64
        elif change == "missing_sample_pc":
            del data["payload"]["samples"][0]["environment_fingerprint"]
        else:
            data["cache_info"] = {"reused": True, "original_run_at": "2026-01-01T00:00:00Z",
                                  "original_evidence": [selected.response_file.model_dump()]}
        with pytest.raises(ValueError):
            validate_response("benchmarks", selected.request, data)

    partial = selected.response.model_dump(mode="json")
    partial["status"] = "INCONCLUSIVE"
    partial["payload"] = {k: v for k, v in partial["payload"].items()
                          if k in ("operation", "samples", "environment_fingerprint")}
    assert validate_response("benchmarks", selected.request, partial).status == "INCONCLUSIVE"
    partial["payload"]["samples"][0]["environment_fingerprint"] = "0" * 64
    with pytest.raises(IntegrityError, match="evaluation PC"):
        validate_response("benchmarks", selected.request, partial)
