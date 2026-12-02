from copy import deepcopy

import pytest

from fasteranything.experiments import compare_repair


class SyntheticService:
    def __init__(self):
        self.store = self
        self.jobs = {}

    def get_capabilities(self):
        return {"fixture": True, "data": {"tools": {"compiler": "v1"}, "provider": "fixture"}}

    def create_job(self, spec):
        job = str(len(self.jobs) + 1)
        self.jobs[job] = spec
        return {"fixture": True, "data": {"job_id": job}}

    def start_job(self, job):
        return self.get_job(job)

    def get_job(self, job):
        return {"fixture": True, "data": {"state": "COMPLETED", "job_id": job}}

    def events(self, job):
        return []

    def records(self, job, kind):
        if kind != "attempt":
            return []
        base = {"target": "f", "language": "Rust", "initial": 1, "tokens_used": None,
                "error_type": "compile_error", "valid": False}
        attempts = [{**base, "number": 1, "repair": 0},
                    {**base, "initial": 2, "number": 2, "repair": 0, "error_type": None,
                     "tokens_used": 50, "valid": True}]
        if self.jobs[job]["policy"]["max_repairs"]:
            attempts.append({**base, "number": 3, "repair": 1, "valid": True, "error_type": None})
        return attempts


def test_matched_experiments_preserve_budgets_and_report_observed_denominators():
    service = SyntheticService()
    spec = {"job_id": "original", "model": "test", "policy": {"max_model_calls": 4},
            "languages": ["Rust"]}
    original = deepcopy(spec)
    report = compare_repair(service, [spec, spec], max_repairs=2)
    one, repaired = report["one_shot"], report["finite_repair"]
    assert len(service.jobs) == 4 and spec == original
    assert all(s["policy"]["max_model_calls"] == 4 for s in service.jobs.values())
    assert one["initial_valid_rate"] == repaired["initial_valid_rate"] == {
        "numerator": 2, "denominator": 4, "rate": 0.5}
    assert one["final_valid_rate"]["rate"] == 0.5 and repaired["final_valid_rate"]["rate"] == 1
    assert repaired["recovery_by_error"]["compile_error"] == {"numerator": 2, "denominator": 2, "rate": 1}
    assert one["recovery_by_error"]["compile_error"]["numerator"] == 0
    assert one["model_calls"] == 4 and repaired["model_calls"] == 6
    assert repaired["observed_tokens"] == 100 and repaired["calls_with_observed_tokens"] == 2
    assert not repaired["token_usage_complete"] and repaired["elapsed_ms"] >= 0 and repaired["fixture"]
    assert one["jobs"][0]["case_sha256"] == repaired["jobs"][0]["case_sha256"]


def test_experiment_rejects_toolchain_drift():
    class Changed(SyntheticService):
        def get_capabilities(self):
            return {"fixture": True, "data": {"tools": {"compiler": str(len(self.jobs))}}}

    service = Changed()
    with pytest.raises(ValueError, match="toolchains changed"):
        compare_repair(service, [{}])
    assert len(service.jobs) == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_rebuilding_saved_response_and_interrupted_reservation(tmp_path, legacy):
    class Retried(SyntheticService):
        def get_job(self, job):
            return {"fixture": True, "data": {"state": "INTERRUPTED", "budgets": {
                "model_calls": {"used": 2, "observed": 1, "unobserved": [2]}}}}

        def records(self, job, kind):
            if kind != "attempt":
                return []
            first = {"number": 1, "initial": 1, "target": "f", "language": "Rust", "repair": 0,
                     "valid": False, "model_call": True, "tokens_used": 15, "error_type": "infrastructure_error"}
            rebuild = {**first, "valid": True, "error_type": None, "model_call": False}
            if legacy:
                del rebuild["model_call"]
            return [first, rebuild]

        def events(self, job):
            return [{"event_type": "unobserved_call", "payload": {"number": 2}}]

    report = compare_repair(Retried(), [{}])["one_shot"]
    assert report["observed_model_calls"] == report["model_calls"] == 1
    assert report["reserved_model_calls"] == 2 and report["unobserved_model_calls"] == 1
    assert report["observed_tokens"] == 15 and report["calls_with_observed_tokens"] == 1
    assert not report["token_usage_complete"]
    assert report["initial_valid_rate"]["rate"] == report["final_valid_rate"]["rate"] == 1.0
    assert report["recovery_by_error"]["infrastructure_error"]["rate"] == 1.0
