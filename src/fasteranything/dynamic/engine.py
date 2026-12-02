"""Core orchestration engine for dynamic differential verification."""

from __future__ import annotations

import hashlib
from pathlib import Path
from time import monotonic
from typing import Any

from pydantic import JsonValue

from fasteranything.contracts.canonical import canonical_bytes, compute_request_sha256
from fasteranything.contracts.envelopes import (
    CacheInfo,
    Context,
    DynamicInput,
    DynamicPrepareInput,
    PreparedTestPlan,
    RequestEnvelope,
    ResponseEnvelope,
    validate_request,
    validate_response,
)
from fasteranything.contracts.models import (
    CheckStatus,
    DynamicComparisonResult,
    FileDigest,
    ObligationResult,
    OptimizationMode,
)
from fasteranything.execution.paths import resolve_workspace_path
from fasteranything.execution.service import ExecutionService, LocalExecutionService

from .comparator import Comparator
from .generator import TestGenerator, load_materialized_plan, save_materialized_plan
from .models import (
    COMPARATOR_VERSION,
    DYNAMIC_MODULE_VERSION,
    BudgetConfig,
    CaseOutcome,
    ChildShrinkRecord,
    DynamicEvidenceReport,
    MaterializedPlan,
    ObligationEvidence,
)
from .observation import ObservationAdapter, verify_artifact_binding
from .shrinker import CounterexampleShrinker

_FAILURE_STATUSES = {
    "MISMATCH",
    "NATIVE_PATH_VIOLATION",
    "CANDIDATE_CRASH",
    "TIME_LIMIT",
    "OUTPUT_LIMIT",
}
_INDETERMINATE_STATUSES = {
    "NOT_RUN",
    "CANCELLED",
    "REFERENCE_UNAVAILABLE",
    "UNCONFIRMED_PATH",
    "UNSUPPORTED_CASE",
}


class DynamicCancelledOrTimeout(RuntimeError):
    """Raised when the dynamic invocation cannot complete a response in time or was cancelled."""


def _context_dict(req: RequestEnvelope) -> dict[str, Any]:
    return {field: getattr(req, field) for field in Context.model_fields}


def _save_evidence_report(
    workspace: Path,
    report: DynamicEvidenceReport,
    *,
    restricted: bool,
) -> FileDigest:
    folder = "restricted" if restricted else "evidence"
    digest_hex = compute_request_sha256(report.model_dump(mode="json"))
    rel = f".fasteranything/dynamic/{folder}/{report.request_id}-{digest_hex[:16]}.json"
    path = resolve_workspace_path(workspace, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = canonical_bytes(report.model_dump(mode="json"))
    path.write_bytes(data)
    return FileDigest(path=rel, sha256=hashlib.sha256(data).hexdigest())


class DynamicEngine:
    """Coordinate plan freezing, isolated execution observation, comparison, and shrinking."""

    def __init__(
        self,
        workspace: Path,
        execution: ExecutionService | None = None,
        *,
        generator: TestGenerator | None = None,
        comparator: Comparator | None = None,
    ) -> None:
        self.workspace = workspace.resolve(strict=True)
        self.execution: ExecutionService = execution or LocalExecutionService(self.workspace)
        self.generator = generator or TestGenerator()
        self.comparator = comparator or Comparator()
        self.adapter = ObservationAdapter(self.workspace, self.execution)
        self.shrinker = CounterexampleShrinker(self.adapter, self.comparator)

    def handle_request(
        self,
        request_data: object,
        *,
        budget: BudgetConfig | None = None,
        cancel_token: str | None = None,
        overall_timeout_ms: int | None = None,
    ) -> ResponseEnvelope:
        """Validate a dynamic request envelope and produce a validated ResponseEnvelope."""
        started = monotonic()
        req = validate_request("dynamic", request_data)
        verify_artifact_binding(self.workspace, req)

        if req.payload.get("operation") == "prepare":
            return self._handle_prepare(req, started=started, budget=budget)
        return self._handle_run(
            req,
            started=started,
            budget=budget,
            cancel_token=cancel_token,
            overall_timeout_ms=overall_timeout_ms,
        )

    def _handle_prepare(
        self,
        req: RequestEnvelope,
        *,
        started: float,
        budget: BudgetConfig | None,
    ) -> ResponseEnvelope:
        prepare_input = DynamicPrepareInput.model_validate(req.payload)
        if req.optimization_mode == OptimizationMode.WHOLE_PROJECT:
            envelope = ResponseEnvelope(
                **_context_dict(req),
                module_id="dynamic",
                module_version=DYNAMIC_MODULE_VERSION,
                status=CheckStatus.UNSUPPORTED,
                diagnostics=["WHOLE_PROJECT optimization_mode is currently UNSUPPORTED"],
                artifacts=[],
                elapsed_ms=max(0.0, (monotonic() - started) * 1000.0),
                fixture=False,
                cache_info=CacheInfo(reused=False, original_evidence=[], original_run_at=None),
                payload={"operation": "prepare"},
            )
            return validate_response("dynamic", req, envelope)

        scenario_manifest, materialized = self.generator.prepare_plan(
            self.workspace, req, prepare_input, budget=budget
        )
        if materialized.unsupported_reasons:
            envelope = ResponseEnvelope(
                **_context_dict(req),
                module_id="dynamic",
                module_version=DYNAMIC_MODULE_VERSION,
                status=CheckStatus.UNSUPPORTED,
                diagnostics=list(materialized.unsupported_reasons),
                artifacts=[],
                elapsed_ms=max(0.0, (monotonic() - started) * 1000.0),
                fixture=False,
                cache_info=CacheInfo(reused=False, original_evidence=[], original_run_at=None),
                payload={"operation": "prepare"},
            )
            return validate_response("dynamic", req, envelope)

        plan_digest = FileDigest.model_validate(save_materialized_plan(self.workspace, materialized))
        prepared_payload = PreparedTestPlan(
            operation="prepare",
            test_plan=scenario_manifest,
            test_plan_sha256=materialized.test_plan_sha256,
        )
        envelope = ResponseEnvelope(
            **_context_dict(req),
            module_id="dynamic",
            module_version=DYNAMIC_MODULE_VERSION,
            status=CheckStatus.INDETERMINATE,
            diagnostics=list(materialized.generation_diagnostics),
            artifacts=[plan_digest],
            elapsed_ms=max(0.0, (monotonic() - started) * 1000.0),
            fixture=False,
            cache_info=CacheInfo(reused=False, original_evidence=[], original_run_at=None),
            payload=prepared_payload.model_dump(mode="json"),
        )
        return validate_response("dynamic", req, envelope)

    def _handle_run(
        self,
        req: RequestEnvelope,
        *,
        started: float,
        budget: BudgetConfig | None,
        cancel_token: str | None,
        overall_timeout_ms: int | None,
    ) -> ResponseEnvelope:
        run_input = DynamicInput.model_validate(req.payload)
        artifact_sha = compute_request_sha256(run_input.artifact.model_dump(mode="json"))
        budget_cfg = budget or BudgetConfig()
        deadline = (
            started + overall_timeout_ms / 1000.0
            if overall_timeout_ms is not None
            else None
        )

        if req.optimization_mode == OptimizationMode.WHOLE_PROJECT:
            empty_res = DynamicComparisonResult(
                artifact_sha256=artifact_sha,
                phase=run_input.phase,
                obligations=[
                    ObligationResult(obligation_id=oid, executed=False, passed=False)
                    for oid in run_input.obligation_ids
                ],
                function_cases_passed=0,
                integration_cases_passed=0,
                passed_scenario_ids=[],
                counterexamples=[],
            )
            envelope = ResponseEnvelope(
                **_context_dict(req),
                module_id="dynamic",
                module_version=DYNAMIC_MODULE_VERSION,
                status=CheckStatus.UNSUPPORTED,
                diagnostics=["WHOLE_PROJECT optimization_mode is currently UNSUPPORTED"],
                artifacts=[],
                elapsed_ms=max(0.0, (monotonic() - started) * 1000.0),
                fixture=False,
                cache_info=CacheInfo(reused=False, original_evidence=[], original_run_at=None),
                payload=empty_res.model_dump(mode="json"),
            )
            return validate_response("dynamic", req, envelope)

        assert req.test_plan_sha256 is not None
        loaded_plan = load_materialized_plan(self.workspace, req.test_plan_sha256)
        if (
            loaded_plan is not None
            and loaded_plan.source_manifest_sha256 == req.source_manifest_sha256
            and loaded_plan.semantic_contract_sha256 == req.semantic_contract_sha256
            and loaded_plan.phase == run_input.phase
            and loaded_plan.obligation_ids == run_input.obligation_ids
            and loaded_plan.required_scenarios == run_input.test_plan.scenarios
        ):
            plan: MaterializedPlan = loaded_plan
        else:
            plan = self.generator.materialize_from_run(self.workspace, req, run_input, budget=budget_cfg)

        if plan.unsupported_reasons:
            res = DynamicComparisonResult(
                artifact_sha256=artifact_sha,
                phase=run_input.phase,
                obligations=[
                    ObligationResult(obligation_id=oid, executed=False, passed=False)
                    for oid in run_input.obligation_ids
                ],
                function_cases_passed=0,
                integration_cases_passed=0,
                passed_scenario_ids=[],
                counterexamples=[],
            )
            envelope = ResponseEnvelope(
                **_context_dict(req),
                module_id="dynamic",
                module_version=DYNAMIC_MODULE_VERSION,
                status=CheckStatus.UNSUPPORTED,
                diagnostics=list(plan.unsupported_reasons),
                artifacts=[],
                elapsed_ms=max(0.0, (monotonic() - started) * 1000.0),
                fixture=False,
                cache_info=CacheInfo(reused=False, original_evidence=[], original_run_at=None),
                payload=res.model_dump(mode="json"),
            )
            return validate_response("dynamic", req, envelope)

        def _check_deadline() -> None:
            if deadline is not None and monotonic() >= deadline:
                raise DynamicCancelledOrTimeout("overall dynamic execution timeout exceeded")

        _check_deadline()
        # 1. Execute baseline and candidate function batches.
        base_fn_obs, _ = self.adapter.observe_function_cases(
            run_input=run_input,
            cases=plan.function_cases,
            is_candidate=False,
            timeout_ms=plan.budget.batch_timeout_ms,
            cancel_token=cancel_token,
        )
        _check_deadline()
        cand_fn_obs, fn_batch_status = self.adapter.observe_function_cases(
            run_input=run_input,
            cases=plan.function_cases,
            is_candidate=True,
            timeout_ms=plan.budget.batch_timeout_ms,
            cancel_token=cancel_token,
        )

        outcomes: list[CaseOutcome] = []
        fn_case_by_id = {c.case_id: c for c in plan.function_cases}
        int_case_by_id = {c.case_id: c for c in plan.integration_cases}

        for case, b_obs, c_obs in zip(plan.function_cases, base_fn_obs, cand_fn_obs):
            outcomes.append(
                self.comparator.compare_function_case(
                    case=case,
                    baseline=b_obs,
                    candidate=c_obs,
                    contract=run_input.semantic_contract,
                    artifact=run_input.artifact,
                )
            )

        # 2. Execute baseline and candidate integration workload cases.
        for int_case in plan.integration_cases:
            _check_deadline()
            if fn_batch_status == "CANCELLED":
                # Preserve non-executed denominator if cancelled earlier.
                from .models import ObservedProcess

                b_proc = ObservedProcess(status="NOT_RUN")
                c_proc = ObservedProcess(status="NOT_RUN")
            else:
                b_proc = self.adapter.observe_integration_case(
                    run_input=run_input,
                    case=int_case,
                    is_candidate=False,
                    timeout_ms=plan.budget.case_timeout_ms,
                    cancel_token=cancel_token,
                )
                c_proc = self.adapter.observe_integration_case(
                    run_input=run_input,
                    case=int_case,
                    is_candidate=True,
                    timeout_ms=plan.budget.case_timeout_ms,
                    cancel_token=cancel_token,
                )
            outcomes.append(
                self.comparator.compare_integration_case(
                    case=int_case,
                    baseline=b_proc,
                    candidate=c_proc,
                    artifact=run_input.artifact,
                )
            )

        # 3. Shrink the first failing case per (kind, status) in isolated child plans.
        shrink_records: list[ChildShrinkRecord] = []
        shrunk_keys: set[tuple[str, str]] = set()
        for outcome in outcomes:
            key = (outcome.kind, outcome.status)
            if outcome.status in _FAILURE_STATUSES and key not in shrunk_keys and len(shrink_records) < 4:
                shrunk_keys.add(key)
                _check_deadline()
                if outcome.kind == "function":
                    fn_case = fn_case_by_id[outcome.case_id]
                    shrink_records.append(
                        self.shrinker.shrink_function_failure(
                            request_id=req.request_id,
                            parent_plan_sha256=plan.test_plan_sha256,
                            run_input=run_input,
                            case=fn_case,
                            initial_outcome=outcome,
                            timeout_ms=plan.budget.case_timeout_ms,
                            shrink_budget=plan.budget.shrink_budget,
                            cancel_token=cancel_token,
                        )
                    )
                else:
                    int_case = int_case_by_id[outcome.case_id]
                    shrink_records.append(
                        self.shrinker.shrink_integration_failure(
                            request_id=req.request_id,
                            parent_plan_sha256=plan.test_plan_sha256,
                            run_input=run_input,
                            case=int_case,
                            initial_outcome=outcome,
                            timeout_ms=plan.budget.case_timeout_ms,
                            shrink_budget=min(8, plan.budget.shrink_budget),
                            cancel_token=cancel_token,
                        )
                    )

        # 4. Aggregate scenario, obligation, and overall verdict.
        outcome_by_case = {o.case_id: o for o in outcomes}
        obligation_evidence: list[ObligationEvidence] = []
        obligation_results: list[ObligationResult] = []
        for oid in run_input.obligation_ids:
            assigned = plan.obligation_to_cases.get(oid, [])
            if not assigned:
                obligation_evidence.append(
                    ObligationEvidence(
                        obligation_id=oid,
                        assigned_case_ids=[],
                        executed=False,
                        passed=False,
                        scope="unassigned",
                        reason="no cases assigned to obligation",
                    )
                )
                obligation_results.append(ObligationResult(obligation_id=oid, executed=False, passed=False))
                continue

            assigned_outcomes = [outcome_by_case[cid] for cid in assigned if cid in outcome_by_case]
            executed = bool(assigned_outcomes) and all(
                o.status not in {"NOT_RUN", "CANCELLED"} for o in assigned_outcomes
            )
            passed = executed and all(o.status == "MATCH" for o in assigned_outcomes)
            if passed:
                reason = f"all {len(assigned_outcomes)} assigned case(s) matched"
            else:
                bad = [f"{o.case_id}:{o.status}" for o in assigned_outcomes if o.status != "MATCH"]
                reason = "; ".join(bad) if bad else "assigned cases missing"
            obligation_evidence.append(
                ObligationEvidence(
                    obligation_id=oid,
                    assigned_case_ids=assigned,
                    executed=executed,
                    passed=passed,
                    scope=f"{len(assigned_outcomes)} case(s)",
                    reason=reason,
                )
            )
            obligation_results.append(ObligationResult(obligation_id=oid, executed=executed, passed=passed))

        passed_scenario_ids: list[str] = []
        for sid in plan.required_scenarios:
            sc_outcomes = [o for o in outcomes if o.scenario_id == sid]
            if sc_outcomes and all(o.status == "MATCH" for o in sc_outcomes):
                passed_scenario_ids.append(sid)

        fn_passed = sum(1 for o in outcomes if o.kind == "function" and o.status == "MATCH")
        int_passed = sum(1 for o in outcomes if o.kind == "integration" and o.status == "MATCH")

        diagnostics = list(plan.generation_diagnostics)
        not_run_count = sum(1 for o in outcomes if o.status == "NOT_RUN")
        if not_run_count:
            diagnostics.append(f"{not_run_count} required case(s) remained NOT_RUN")

        has_failure = any(o.status in _FAILURE_STATUSES for o in outcomes)
        has_flaky = any(not sr.deterministic for sr in shrink_records)
        has_indeterminate = any(o.status in _INDETERMINATE_STATUSES for o in outcomes) or has_flaky

        if has_failure and not has_flaky:
            status = CheckStatus.FAIL
        elif (
            not has_failure
            and not has_indeterminate
            and len(plan.function_cases) >= 1
            and len(plan.integration_cases) >= 1
            and set(passed_scenario_ids) == set(plan.required_scenarios)
            and all(ob.executed and ob.passed for ob in obligation_results)
        ):
            status = CheckStatus.PASS
        else:
            status = CheckStatus.INDETERMINATE

        for o in outcomes:
            if o.status != "MATCH":
                diagnostics.append(f"{o.case_id} ({o.status}): {o.reason}")

        is_restricted = run_input.phase == "final_confirmation"
        evidence_report = DynamicEvidenceReport(
            module_version=DYNAMIC_MODULE_VERSION,
            comparator_version=COMPARATOR_VERSION,
            request_id=req.request_id,
            job_id=req.job_id,
            candidate_id=run_input.artifact.candidate_id,
            phase=run_input.phase,
            test_plan_sha256=plan.test_plan_sha256,
            restricted=is_restricted,
            seed=plan.seed,
            case_outcomes=outcomes,
            obligation_evidence=obligation_evidence,
            shrink_records=shrink_records,
            diagnostics=diagnostics,
        )
        evidence_digest = _save_evidence_report(self.workspace, evidence_report, restricted=is_restricted)

        counterexamples: list[dict[str, JsonValue]] = []
        if is_restricted:
            # Restricted channel: keep confirmation inputs/expected outputs out of public payload.
            for o in outcomes:
                if o.status in _FAILURE_STATUSES:
                    counterexamples.append(
                        {
                            "phase": "final_confirmation",
                            "case_id": o.case_id,
                            "scenario_id": o.scenario_id,
                            "status": o.status,
                            "reason": o.reason,
                            "obligation_ids": list(o.obligation_ids),
                            "restricted_evidence_path": evidence_digest.path,
                        }
                    )
        else:
            shrink_by_case = {sr.parent_case_id: sr for sr in shrink_records}
            for o in outcomes:
                if o.status in _FAILURE_STATUSES:
                    sr = shrink_by_case.get(o.case_id)
                    entry: dict[str, JsonValue] = {
                        "case_id": o.case_id,
                        "scenario_id": o.scenario_id,
                        "kind": o.kind,
                        "status": o.status,
                        "reason": o.reason,
                        "obligation_ids": list(o.obligation_ids),
                    }
                    if sr is not None:
                        entry.update(
                            {
                                "child_plan_id": sr.child_plan_id,
                                "child_plan_sha256": sr.child_plan_sha256,
                                "parent_plan_sha256": sr.parent_plan_sha256,
                                "minimized_input": sr.minimized_input,
                                "repro_command": list(sr.repro_command),
                                "diff": sr.diff,
                                "deterministic": sr.deterministic,
                            }
                        )
                    counterexamples.append(entry)

        dynamic_result = DynamicComparisonResult(
            artifact_sha256=artifact_sha,
            phase=run_input.phase,
            obligations=obligation_results,
            function_cases_passed=fn_passed,
            integration_cases_passed=int_passed,
            passed_scenario_ids=passed_scenario_ids,
            counterexamples=counterexamples,
        )
        envelope = ResponseEnvelope(
            **_context_dict(req),
            module_id="dynamic",
            module_version=DYNAMIC_MODULE_VERSION,
            status=status,
            diagnostics=diagnostics,
            artifacts=[evidence_digest],
            elapsed_ms=max(0.0, (monotonic() - started) * 1000.0),
            fixture=False,
            cache_info=CacheInfo(reused=False, original_evidence=[], original_run_at=None),
            payload=dynamic_result.model_dump(mode="json"),
        )
        return validate_response("dynamic", req, envelope)


def evaluate_dynamic(
    workspace: Path,
    request_data: object,
    *,
    execution: ExecutionService | None = None,
    budget: BudgetConfig | None = None,
    cancel_token: str | None = None,
    overall_timeout_ms: int | None = None,
) -> ResponseEnvelope:
    """Public Python API for executing a dynamic prepare or run request."""
    engine = DynamicEngine(workspace, execution=execution)
    return engine.handle_request(
        request_data,
        budget=budget,
        cancel_token=cancel_token,
        overall_timeout_ms=overall_timeout_ms,
    )


def run_dynamic(
    workspace: Path,
    request_data: object,
    *,
    execution: ExecutionService | None = None,
    budget: BudgetConfig | None = None,
    cancel_token: str | None = None,
    overall_timeout_ms: int | None = None,
) -> DynamicComparisonResult:
    """Public Python API returning the validated DynamicComparisonResult for a run request."""
    envelope = evaluate_dynamic(
        workspace,
        request_data,
        execution=execution,
        budget=budget,
        cancel_token=cancel_token,
        overall_timeout_ms=overall_timeout_ms,
    )
    return DynamicComparisonResult.model_validate(envelope.payload)


def prepare_dynamic(
    workspace: Path,
    request_data: object,
    *,
    execution: ExecutionService | None = None,
    budget: BudgetConfig | None = None,
) -> ResponseEnvelope:
    """Public Python API for executing a dynamic prepare request."""
    return evaluate_dynamic(workspace, request_data, execution=execution, budget=budget)
