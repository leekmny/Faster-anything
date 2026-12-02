"""Counterexample shrinking in an isolated child plan preserving parent denominator."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fasteranything.contracts.canonical import canonical_bytes
from fasteranything.contracts.envelopes import DynamicInput
from fasteranything.contracts.tagged_codec import decode, encode

from .comparator import Comparator
from .models import (
    CaseOutcome,
    ChildShrinkRecord,
    FunctionCaseSpec,
    IntegrationCaseSpec,
)
from .observation import ObservationAdapter

_FAILURE_STATUSES = {
    "MISMATCH",
    "NATIVE_PATH_VIOLATION",
    "CANDIDATE_CRASH",
    "TIME_LIMIT",
    "OUTPUT_LIMIT",
}


def _shrink_candidates(value: Any) -> list[Any]:
    """Generate progressively smaller values staying within Python structural types."""
    candidates: list[Any] = []
    if isinstance(value, list):
        if value:
            candidates.append([])
            if len(value) > 1:
                mid = len(value) // 2
                candidates.append(value[:mid])
                candidates.append(value[mid:])
                for idx in range(min(len(value), 8)):
                    candidates.append(value[:idx] + value[idx + 1 :])
            # Shrink individual elements.
            for idx, item in enumerate(value[:6]):
                for sub in _shrink_candidates(item):
                    nxt = list(value)
                    nxt[idx] = sub
                    candidates.append(nxt)
    elif isinstance(value, bytes):
        if value:
            candidates.append(b"")
            if len(value) > 1:
                mid = len(value) // 2
                candidates.append(value[:mid])
                candidates.append(value[mid:])
                candidates.append(value[:-1])
    elif isinstance(value, str):
        if value:
            candidates.append("")
            if len(value) > 1:
                mid = len(value) // 2
                candidates.append(value[:mid])
                candidates.append(value[:-1])
    elif isinstance(value, int) and not isinstance(value, bool):
        if value != 0:
            candidates.append(0)
            if abs(value) > 1:
                candidates.append(value // 2 if value > 0 else -((-value) // 2))
                candidates.append(value - 1 if value > 0 else value + 1)
    return candidates


class CounterexampleShrinker:
    """Shrink failing cases using a separate child plan without altering parent metrics."""

    def __init__(self, adapter: ObservationAdapter, comparator: Comparator) -> None:
        self.adapter = adapter
        self.comparator = comparator

    def shrink_function_failure(
        self,
        *,
        request_id: str,
        parent_plan_sha256: str,
        run_input: DynamicInput,
        case: FunctionCaseSpec,
        initial_outcome: CaseOutcome,
        timeout_ms: int,
        shrink_budget: int = 20,
        cancel_token: str | None = None,
    ) -> ChildShrinkRecord:
        current_args = [decode(a) for a in case.args]
        current_kwargs = {k: decode(v) for k, v in case.kwargs.items()}
        current_outcome = initial_outcome
        attempts = 0

        # First confirm determinism by re-running the failing input once if budget > 0.
        deterministic = True
        flaky_notes: str | None = None
        if shrink_budget > 0:
            recheck_outcome = self._eval_fn(
                run_input, case, current_args, current_kwargs, timeout_ms, cancel_token
            )
            attempts += 1
            if recheck_outcome.status != initial_outcome.status:
                deterministic = False
                flaky_notes = (
                    f"intermittent failure: initial={initial_outcome.status}, recheck={recheck_outcome.status}"
                )

        if deterministic and shrink_budget > 1:
            improved = True
            while improved and attempts < shrink_budget:
                improved = False
                round_limit = min(6, shrink_budget - attempts)
                trial_inputs: list[tuple[list[Any], dict[str, Any]]] = []
                for idx, arg_val in enumerate(current_args):
                    for candidate_val in _shrink_candidates(arg_val):
                        if len(trial_inputs) >= round_limit:
                            break
                        trial_args = list(current_args)
                        trial_args[idx] = candidate_val
                        trial_inputs.append((trial_args, current_kwargs))
                    if len(trial_inputs) >= round_limit:
                        break
                if not trial_inputs:
                    break
                attempts += len(trial_inputs)
                trial_outcomes = self._eval_fn_batch(
                    run_input, case, trial_inputs, timeout_ms, cancel_token
                )
                for (t_args, _), outcome in zip(trial_inputs, trial_outcomes):
                    if outcome.status == initial_outcome.status:
                        current_args = t_args
                        current_outcome = outcome
                        improved = True
                        break

        encoded_args = [encode(a) for a in current_args]
        encoded_kwargs = {k: encode(v) for k, v in current_kwargs.items()}
        child_plan_id = f"shrink-{case.case_id}"
        child_doc = {
            "child_plan_id": child_plan_id,
            "parent_request_id": request_id,
            "parent_plan_sha256": parent_plan_sha256,
            "parent_case_id": case.case_id,
            "args": encoded_args,
            "kwargs": encoded_kwargs,
        }
        child_sha = hashlib.sha256(canonical_bytes(child_doc)).hexdigest()

        return ChildShrinkRecord(
            child_plan_id=child_plan_id,
            child_plan_sha256=child_sha,
            parent_request_id=request_id,
            parent_plan_sha256=parent_plan_sha256,
            parent_case_id=case.case_id,
            kind="function",
            attempts=attempts,
            minimized_input={
                "function": case.function,
                "args": encoded_args,
                "kwargs": encoded_kwargs,
            },
            repro_command=[
                "python",
                "-c",
                f"from {case.module_path[:-3].replace('/', '.')} import {case.function}; "
                f"print({case.function}(*{encoded_args!r}, **{encoded_kwargs!r}))",
            ],
            diff={
                "status": current_outcome.status,
                "reason": current_outcome.reason,
                "expected": current_outcome.baseline_summary,
                "actual": current_outcome.candidate_summary,
            },
            deterministic=deterministic,
            flaky_notes=flaky_notes,
        )

    def shrink_integration_failure(
        self,
        *,
        request_id: str,
        parent_plan_sha256: str,
        run_input: DynamicInput,
        case: IntegrationCaseSpec,
        initial_outcome: CaseOutcome,
        timeout_ms: int,
        shrink_budget: int = 8,
        cancel_token: str | None = None,
    ) -> ChildShrinkRecord:
        current_case = case
        current_outcome = initial_outcome
        attempts = 0
        deterministic = True
        flaky_notes: str | None = None

        # Try shrinking JSON staged file payloads if present (e.g. list input).
        for fname, content in list(case.staged_files.items()):
            if attempts >= shrink_budget:
                break
            try:
                parsed = json.loads(content)
            except ValueError:
                continue
            if isinstance(parsed, list):
                for candidate_list in _shrink_candidates(parsed):
                    if attempts >= shrink_budget:
                        break
                    attempts += 1
                    trial_staged = dict(current_case.staged_files)
                    trial_staged[fname] = json.dumps(candidate_list)
                    trial_case = current_case.model_copy(update={"staged_files": trial_staged})
                    base_obs = self.adapter.observe_integration_case(
                        run_input=run_input,
                        case=trial_case,
                        is_candidate=False,
                        timeout_ms=timeout_ms,
                        cancel_token=cancel_token,
                    )
                    cand_obs = self.adapter.observe_integration_case(
                        run_input=run_input,
                        case=trial_case,
                        is_candidate=True,
                        timeout_ms=timeout_ms,
                        cancel_token=cancel_token,
                    )
                    outcome = self.comparator.compare_integration_case(
                        case=trial_case,
                        baseline=base_obs,
                        candidate=cand_obs,
                        artifact=run_input.artifact,
                    )
                    if outcome.status == initial_outcome.status and outcome.status in _FAILURE_STATUSES:
                        current_case = trial_case
                        current_outcome = outcome

        child_plan_id = f"shrink-{case.case_id}"
        child_doc = {
            "child_plan_id": child_plan_id,
            "parent_request_id": request_id,
            "parent_plan_sha256": parent_plan_sha256,
            "parent_case_id": case.case_id,
            "argv": current_case.argv,
            "staged_files": current_case.staged_files,
        }
        child_sha = hashlib.sha256(canonical_bytes(child_doc)).hexdigest()

        return ChildShrinkRecord(
            child_plan_id=child_plan_id,
            child_plan_sha256=child_sha,
            parent_request_id=request_id,
            parent_plan_sha256=parent_plan_sha256,
            parent_case_id=case.case_id,
            kind="integration",
            attempts=attempts,
            minimized_input={
                "argv": list(current_case.argv),
                "staged_files": dict(current_case.staged_files),
            },
            repro_command=["python", *current_case.argv],
            diff={
                "status": current_outcome.status,
                "reason": current_outcome.reason,
                "expected": current_outcome.baseline_summary,
                "actual": current_outcome.candidate_summary,
            },
            deterministic=deterministic,
            flaky_notes=flaky_notes,
        )

    def _eval_fn(
        self,
        run_input: DynamicInput,
        case: FunctionCaseSpec,
        args: list[Any],
        kwargs: dict[str, Any],
        timeout_ms: int,
        cancel_token: str | None,
    ) -> CaseOutcome:
        return self._eval_fn_batch(
            run_input, case, [(args, kwargs)], timeout_ms, cancel_token
        )[0]

    def _eval_fn_batch(
        self,
        run_input: DynamicInput,
        case: FunctionCaseSpec,
        inputs: list[tuple[list[Any], dict[str, Any]]],
        timeout_ms: int,
        cancel_token: str | None,
    ) -> list[CaseOutcome]:
        trial_cases = [
            case.model_copy(
                update={
                    "case_id": f"{case.case_id}-shrink-{idx}",
                    "args": [encode(a) for a in args],
                    "kwargs": {k: encode(v) for k, v in kwargs.items()},
                }
            )
            for idx, (args, kwargs) in enumerate(inputs)
        ]
        base_obs, _ = self.adapter.observe_function_cases(
            run_input=run_input,
            cases=trial_cases,
            is_candidate=False,
            timeout_ms=timeout_ms,
            cancel_token=cancel_token,
        )
        cand_obs, _ = self.adapter.observe_function_cases(
            run_input=run_input,
            cases=trial_cases,
            is_candidate=True,
            timeout_ms=timeout_ms,
            cancel_token=cancel_token,
        )
        return [
            self.comparator.compare_function_case(
                case=t_case,
                baseline=b_obs,
                candidate=c_obs,
                contract=run_input.semantic_contract,
                artifact=run_input.artifact,
            )
            for t_case, b_obs, c_obs in zip(trial_cases, base_obs, cand_obs)
        ]
