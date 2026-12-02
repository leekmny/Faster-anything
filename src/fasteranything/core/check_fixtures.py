"""Synthetic protocol partner. All timings, intervals and observations are test data."""

from pathlib import Path
from typing import Any

from fasteranything.contracts import RequestEnvelope, compute_request_sha256
from fasteranything.execution import ExecutionService
from .adapters import ModuleID

FIXTURE_VERSION = "synthetic-stage3-v1"
CASES = {"improved", "baseline_retained", "inconclusive", "insufficient_samples", "static_fail",
         "dynamic_mismatch", "final_mismatch"}
_FINGERPRINT = compute_request_sha256("synthetic-evaluation-environment")


class FixtureModule:
    deterministic_version = FIXTURE_VERSION

    def __init__(self, module: ModuleID, case: str):
        if case not in CASES:
            raise ValueError("unknown synthetic scenario")
        self.module = module
        self.case = case

    def __call__(self, request: RequestEnvelope, *, workspace: Path, execution: ExecutionService,
                 timeout_ms: int, cancel_token: str | None) -> object:
        if self.module == "benchmarks":
            status, payload = self._benchmark(request)
        elif self.module == "static":
            failed = self.case == "static_fail"
            status = "FAIL" if failed else "PASS"
            payload = {"artifact_sha256": compute_request_sha256(request.payload["artifact"]),
                       "required_checks_complete": True,
                       "blocking_diagnostics": ["synthetic static violation"] if failed else [],
                       "obligations": [{"obligation_id": "public-contract",
                                        "description": "Check the declared observable behavior."}]}
        else:
            status, payload = self._dynamic(request)
        return {**request.model_dump(mode="json"), "fixture": True, "status": status,
                "module_id": self.module, "module_version": FIXTURE_VERSION, "elapsed_ms": 0,
                "diagnostics": ["Synthetic fixture response"], "artifacts": [], "payload": payload,
                "cache_info": {"reused": False, "original_evidence": [], "original_run_at": None}}

    def _dynamic(self, request: RequestEnvelope) -> tuple[str, dict[str, Any]]:
        phase = request.payload["phase"]
        scenarios = [f"{phase}-function", f"{phase}-integration"]
        if request.payload["operation"] == "prepare":
            plan = {"plan_id": f"synthetic-{phase}", "scenarios": scenarios}
            return "INDETERMINATE", {"operation": "prepare", "test_plan": plan,
                                     "test_plan_sha256": compute_request_sha256(plan)}
        failed = self.case == "dynamic_mismatch" or (
            self.case == "final_mismatch" and phase == "final_confirmation")
        obligations = request.payload["obligation_ids"]
        assert isinstance(obligations, list)
        return ("FAIL" if failed else "PASS"), {
            "artifact_sha256": compute_request_sha256(request.payload["artifact"]), "phase": phase,
            "obligations": [{"obligation_id": oid, "executed": True, "passed": not failed}
                            for oid in obligations], "function_cases_passed": int(not failed),
            "integration_cases_passed": int(not failed), "passed_scenario_ids": [] if failed else scenarios,
            "counterexamples": [{"case": "synthetic behavior mismatch"}] if failed else [],
        }

    def _benchmark(self, request: RequestEnvelope) -> tuple[str, dict[str, Any]]:
        phase = request.payload["phase"]
        workloads = [f"{phase}-workload", f"{phase}-function"]
        blocks = ["pair-a", "pair-b", "pair-c"]
        if request.payload["operation"] == "prepare":
            plan = {"plan_id": f"synthetic-{phase}", "target_set_sha256": request.target_set_sha256,
                    "workload_ids": workloads, "block_ids": blocks, "unit": "ns",
                    "workload_roles": {workloads[0]: "full_workload", workloads[1]: "function"}}
            return "COMPLETED", {"operation": "prepare", "plan": plan,
                                  "benchmark_plan_sha256": compute_request_sha256(plan)}
        intervals = {"baseline_retained": (1.01, 1.07), "inconclusive": (1.02, 1.22)}
        interval = intervals.get(self.case, (1.12, 1.20))
        sufficient = self.case != "insufficient_samples"
        metrics, samples = {}, []
        for target in request.comparison_targets or []:
            baseline = target.role == "baseline"
            workload_ns = 1160 if baseline else {
                "baseline_retained": 1115, "inconclusive": 1036,
            }.get(self.case, 1000)
            function_ns = 100 if baseline else 50
            metrics[target.target_id] = {
                "workload_median_ns": workload_ns, "function_median_ns": function_ns,
                "workload_ci95": None if baseline or not sufficient else interval,
                "function_ci95": None if baseline or not sufficient else (1.90, 2.10),
                "sufficient_samples": sufficient,
            }
            for workload, elapsed in zip(workloads, [workload_ns, function_ns], strict=True):
                for block in blocks:
                    samples.append({"target_id": target.target_id, "target_sha256":
                                    compute_request_sha256(target.model_dump(mode="json")),
                                    "benchmark_plan_sha256": request.benchmark_plan_sha256,
                                    "environment_fingerprint": _FINGERPRINT,
                                    "workload_id": workload, "block_id": block,
                                    "unit": "ns", "elapsed": elapsed})
        return "COMPLETED", {"operation": "run", "samples": samples, "metrics": metrics,
                             "environment_fingerprint": _FINGERPRINT,
                             "ranking_uncertain": len(metrics) > 2}
