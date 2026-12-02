"""Versioned semantic comparator enforcing SemanticContract and native-path rules."""

from __future__ import annotations

import base64
import json
import math
import re
from typing import Any

from fasteranything.contracts.models import CandidateArtifact, SemanticContract
from fasteranything.contracts.tagged_codec import NumericArray, decode

from .models import (
    COMPARATOR_VERSION,
    CaseOutcome,
    ExpectedPath,
    FunctionCaseSpec,
    IntegrationCaseSpec,
    IntegrationNormalization,
    ObservedCall,
    ObservedProcess,
)


def _allows_bool_int(contract: SemanticContract) -> bool:
    p = contract.bool_int_policy.casefold()
    return any(tok in p for tok in ("equivalent", "coerce", "allow_bool")) and "exclude" not in p


def _allows_bytes_str(contract: SemanticContract) -> bool:
    p = contract.bytes_str_policy.casefold()
    return "equivalent" in p or "coerce" in p


def _allows_nan_equal(contract: SemanticContract) -> bool:
    p = contract.nonfinite_policy.casefold()
    return "equal_nan" in p or "allow_nan" in p or "ieee" in p


def _distinguishes_signed_zero(contract: SemanticContract) -> bool:
    p = contract.nonfinite_policy.casefold()
    return "signed_zero" in p or "-0.0" in p or "strict" in p


def _allows_mutation(contract: SemanticContract) -> bool:
    p = contract.mutation_policy.casefold()
    return "allow" in p or "in_place" in p


def _requires_no_alias(contract: SemanticContract) -> bool:
    p = contract.alias_policy.casefold()
    return any(tok in p for tok in ("preserve", "no_alias", "distinct", "copy"))


def _values_match(
    expected: Any,
    actual: Any,
    contract: SemanticContract,
    path: str = "$",
) -> str | None:
    """Return None if expected and actual match under contract, else mismatch description."""
    # Strict bool vs int distinction.
    if isinstance(expected, bool) or isinstance(actual, bool):
        if type(expected) is not type(actual):
            if _allows_bool_int(contract) and isinstance(expected, (bool, int)) and isinstance(actual, (bool, int)):
                if int(expected) != int(actual):
                    return f"{path}: {expected!r} != {actual!r}"
                return None
            return f"{path}: type mismatch ({type(expected).__name__} vs {type(actual).__name__})"
        return None if expected is actual else f"{path}: bool mismatch ({expected!r} vs {actual!r})"

    # Strict bytes vs str distinction.
    if isinstance(expected, (bytes, str)) or isinstance(actual, (bytes, str)):
        if type(expected) is not type(actual):
            if _allows_bytes_str(contract) and isinstance(expected, (bytes, str)) and isinstance(actual, (bytes, str)):
                e_b = expected.encode("utf-8") if isinstance(expected, str) else expected
                a_b = actual.encode("utf-8") if isinstance(actual, str) else actual
                return None if e_b == a_b else f"{path}: bytes/str value mismatch"
            return f"{path}: type mismatch ({type(expected).__name__} vs {type(actual).__name__})"
        return None if expected == actual else f"{path}: value mismatch ({expected!r} vs {actual!r})"

    if expected is None or actual is None:
        return None if expected is actual else f"{path}: {expected!r} != {actual!r}"

    if isinstance(expected, int) and isinstance(actual, int):
        return None if expected == actual else f"{path}: int mismatch ({expected} != {actual})"

    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        if type(expected) is not type(actual) and (isinstance(expected, int) or isinstance(actual, int)):
            if contract.float_abs_tol == 0 and contract.float_rel_tol == 0:
                return f"{path}: numeric type mismatch ({type(expected).__name__} vs {type(actual).__name__})"
        ef = float(expected)
        af = float(actual)
        if math.isnan(ef) or math.isnan(af):
            if math.isnan(ef) and math.isnan(af) and _allows_nan_equal(contract):
                return None
            return f"{path}: NaN mismatch ({ef!r} vs {af!r})"
        if not math.isfinite(ef) or not math.isfinite(af):
            return None if ef == af else f"{path}: non-finite mismatch ({ef!r} vs {af!r})"
        if ef == 0.0 and af == 0.0 and _distinguishes_signed_zero(contract):
            if math.copysign(1.0, ef) != math.copysign(1.0, af):
                return f"{path}: signed zero mismatch ({ef!r} vs {af!r})"
        tol = float(contract.float_abs_tol) + float(contract.float_rel_tol) * max(abs(ef), abs(af))
        if abs(ef - af) <= tol:
            return None
        return f"{path}: float mismatch ({ef!r} vs {af!r}, tol={tol})"

    if isinstance(expected, tuple) or isinstance(actual, tuple):
        if type(expected) is not type(actual):
            return f"{path}: container type mismatch ({type(expected).__name__} vs {type(actual).__name__})"
        if len(expected) != len(actual):
            return f"{path}: tuple length {len(expected)} != {len(actual)}"
        for i, (e_item, a_item) in enumerate(zip(expected, actual)):
            err = _values_match(e_item, a_item, contract, f"{path}[{i}]")
            if err:
                return err
        return None

    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return f"{path}: list length {len(expected)} != {len(actual)}"
        for i, (e_item, a_item) in enumerate(zip(expected, actual)):
            err = _values_match(e_item, a_item, contract, f"{path}[{i}]")
            if err:
                return err
        return None

    if isinstance(expected, dict) and isinstance(actual, dict):
        if set(expected.keys()) != set(actual.keys()):
            return f"{path}: dict keys mismatch ({sorted(expected)} vs {sorted(actual)})"
        for k in expected:
            err = _values_match(expected[k], actual[k], contract, f"{path}[{k!r}]")
            if err:
                return err
        return None

    if isinstance(expected, NumericArray) and isinstance(actual, NumericArray):
        if expected != actual:
            return f"{path}: NumericArray mismatch ({expected.dtype}{expected.shape} vs {actual.dtype}{actual.shape})"
        return None

    if type(expected) is not type(actual):
        return f"{path}: type mismatch ({type(expected).__name__} vs {type(actual).__name__})"
    return None if expected == actual else f"{path}: value mismatch"


def _verify_native_execution(
    *,
    expected_path: ExpectedPath,
    native_calls: int | None,
    fallback_calls: int | None,
    loaded_binaries: list[Any],
    symbol_entries: list[str],
    artifact: CandidateArtifact,
) -> tuple[str, bool, str]:
    """Return (status: 'OK'|'VIOLATION'|'UNCONFIRMED', verified_bool, reason)."""
    if expected_path != "native":
        return "OK", False, "guard/fallback path allowed"

    binary_loaded = any(b.sha256 == artifact.binary.sha256 for b in loaded_binaries)
    entered_symbol = len(symbol_entries) > 0

    # Explicit fallback violation or zero native calls when observable.
    if native_calls is not None and native_calls == 0:
        return (
            "VIOLATION",
            False,
            f"required native path violated: native_calls=0, fallback_calls={fallback_calls}",
        )
    if fallback_calls is not None and fallback_calls > 0 and (native_calls or 0) == 0:
        return (
            "VIOLATION",
            False,
            f"required native path fell back to Python: fallback_calls={fallback_calls}",
        )

    # Strong verification requires BOTH matching loaded binary digest AND actual native call/symbol entry.
    if binary_loaded and (entered_symbol or (native_calls is not None and native_calls > 0)):
        return "OK", True, "loaded binary hash and native call verified"

    return (
        "UNCONFIRMED",
        False,
        "native execution path unconfirmed (missing loaded binary hash match or symbol entry)",
    )


def _normalize_bytes(raw: bytes, norm: IntegrationNormalization, is_stderr: bool = False) -> bytes:
    if is_stderr and norm.ignore_stderr:
        return b""
    text: str | None = None
    if norm.normalize_temp_paths or norm.normalize_json or norm.normalize_csv_newlines:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw
    if text is None:
        return raw
    if norm.normalize_temp_paths:
        text = re.sub(r"\.fa-dyn-(?:fn|int)-[0-9a-f]+", ".fa-dyn-STAGE", text)
    if norm.normalize_csv_newlines:
        text = text.replace("\r\n", "\n")
    if norm.normalize_json:
        try:
            parsed = json.loads(text)
            text = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
        except ValueError:
            pass
    return text.encode("utf-8")


class Comparator:
    """Versioned differential comparator."""

    version: str = COMPARATOR_VERSION

    def compare_function_case(
        self,
        *,
        case: FunctionCaseSpec,
        baseline: ObservedCall,
        candidate: ObservedCall,
        contract: SemanticContract,
        artifact: CandidateArtifact,
    ) -> CaseOutcome:
        base_summary = {
            "status": baseline.status,
            "value": baseline.value,
            "exception_type": baseline.exception_type,
        }
        cand_summary: dict[str, Any] = {
            "status": candidate.status,
            "value": candidate.value,
            "exception_type": candidate.exception_type,
            "native_calls": candidate.native_calls,
            "fallback_calls": candidate.fallback_calls,
        }

        if candidate.status == "NOT_RUN":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="function",
                expected_path=case.expected_path,
                status="NOT_RUN",
                reason="not executed after prior failure/termination",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if candidate.status == "CANCELLED":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="function",
                expected_path=case.expected_path,
                status="CANCELLED",
                reason="candidate execution cancelled",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if candidate.status == "TIMEOUT":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="function",
                expected_path=case.expected_path,
                status="TIME_LIMIT",
                reason="candidate worker timed out",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if candidate.status in ("INTERRUPTED", "ERROR"):
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="function",
                expected_path=case.expected_path,
                status="CANDIDATE_CRASH",
                reason=candidate.diagnostic or f"candidate worker {candidate.status}",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        if baseline.status not in ("RETURNED", "RAISED"):
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="function",
                expected_path=case.expected_path,
                status="REFERENCE_UNAVAILABLE",
                reason=f"baseline unavailable ({baseline.status})",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        # Exception comparison.
        if baseline.status == "RAISED" or candidate.status == "RAISED":
            if baseline.status != candidate.status:
                return CaseOutcome(
                    case_id=case.case_id,
                    scenario_id=case.scenario_id,
                    kind="function",
                    expected_path=case.expected_path,
                    status="MISMATCH",
                    reason=f"exception mismatch (baseline={baseline.status}:{baseline.exception_type}, candidate={candidate.status}:{candidate.exception_type})",
                    obligation_ids=list(case.obligation_ids),
                    baseline_summary=base_summary,
                    candidate_summary=cand_summary,
                )
            if baseline.exception_type != candidate.exception_type:
                return CaseOutcome(
                    case_id=case.case_id,
                    scenario_id=case.scenario_id,
                    kind="function",
                    expected_path=case.expected_path,
                    status="MISMATCH",
                    reason=f"exception type mismatch ({baseline.exception_type} vs {candidate.exception_type})",
                    obligation_ids=list(case.obligation_ids),
                    baseline_summary=base_summary,
                    candidate_summary=cand_summary,
                )
        else:
            exp_val = decode(baseline.value)
            act_val = decode(candidate.value)
            diff = _values_match(exp_val, act_val, contract)
            if diff is not None:
                return CaseOutcome(
                    case_id=case.case_id,
                    scenario_id=case.scenario_id,
                    kind="function",
                    expected_path=case.expected_path,
                    status="MISMATCH",
                    reason=diff,
                    obligation_ids=list(case.obligation_ids),
                    baseline_summary=base_summary,
                    candidate_summary=cand_summary,
                )

        # Mutation & alias checks.
        if candidate.mutated and not _allows_mutation(contract):
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="function",
                expected_path=case.expected_path,
                status="MISMATCH",
                reason="candidate mutated caller input violating mutation_policy",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if baseline.post_args is not None and candidate.post_args is not None:
            for idx, (b_arg, c_arg) in enumerate(zip(baseline.post_args, candidate.post_args)):
                diff = _values_match(decode(b_arg), decode(c_arg), contract, f"post_args[{idx}]")
                if diff is not None:
                    return CaseOutcome(
                        case_id=case.case_id,
                        scenario_id=case.scenario_id,
                        kind="function",
                        expected_path=case.expected_path,
                        status="MISMATCH",
                        reason=f"post-call argument divergence: {diff}",
                        obligation_ids=list(case.obligation_ids),
                        baseline_summary=base_summary,
                        candidate_summary=cand_summary,
                    )
        if _requires_no_alias(contract) and candidate.return_aliases_input and not baseline.return_aliases_input:
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="function",
                expected_path=case.expected_path,
                status="MISMATCH",
                reason="candidate return value unexpectedly aliases input object",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if not candidate.arg_aliases_preserved:
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="function",
                expected_path=case.expected_path,
                status="MISMATCH",
                reason="candidate broke input argument aliasing",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        # Native execution path verification.
        path_state, verified, path_reason = _verify_native_execution(
            expected_path=case.expected_path,
            native_calls=candidate.native_calls,
            fallback_calls=candidate.fallback_calls,
            loaded_binaries=candidate.loaded_binaries,
            symbol_entries=candidate.symbol_entries,
            artifact=artifact,
        )
        if path_state == "VIOLATION":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="function",
                expected_path=case.expected_path,
                status="NATIVE_PATH_VIOLATION",
                reason=path_reason,
                obligation_ids=list(case.obligation_ids),
                native_verified=False,
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if path_state == "UNCONFIRMED":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="function",
                expected_path=case.expected_path,
                status="UNCONFIRMED_PATH",
                reason=path_reason,
                obligation_ids=list(case.obligation_ids),
                native_verified=False,
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        return CaseOutcome(
            case_id=case.case_id,
            scenario_id=case.scenario_id,
            kind="function",
            expected_path=case.expected_path,
            status="MATCH",
            reason=f"matched ({path_reason})",
            obligation_ids=list(case.obligation_ids),
            native_verified=verified,
            baseline_summary=base_summary,
            candidate_summary=cand_summary,
        )

    def compare_integration_case(
        self,
        *,
        case: IntegrationCaseSpec,
        baseline: ObservedProcess,
        candidate: ObservedProcess,
        artifact: CandidateArtifact,
    ) -> CaseOutcome:
        base_summary: dict[str, Any] = {
            "status": baseline.status,
            "returncode": baseline.returncode,
            "stdout_b64": baseline.stdout_b64,
            "changed_files": [c.path for c in baseline.file_changes],
        }
        cand_summary: dict[str, Any] = {
            "status": candidate.status,
            "returncode": candidate.returncode,
            "stdout_b64": candidate.stdout_b64,
            "changed_files": [c.path for c in candidate.file_changes],
            "native_calls": candidate.native_calls,
            "fallback_calls": candidate.fallback_calls,
        }

        if candidate.status == "NOT_RUN":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="NOT_RUN",
                reason="integration case not executed",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if candidate.status == "CANCELLED":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="CANCELLED",
                reason="integration execution cancelled",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if candidate.status == "TIMEOUT":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="TIME_LIMIT",
                reason="integration process timed out",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if candidate.status == "ERROR":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="CANDIDATE_CRASH",
                reason=candidate.diagnostic or "integration process failed to execute",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if candidate.stdout_truncated or candidate.stderr_truncated:
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="OUTPUT_LIMIT",
                reason="candidate process exceeded output limit",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        if baseline.status != "COMPLETED":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="REFERENCE_UNAVAILABLE",
                reason=f"baseline process unavailable ({baseline.status})",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        if baseline.returncode != candidate.returncode:
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="MISMATCH",
                reason=f"exit code mismatch ({baseline.returncode} vs {candidate.returncode})",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        b_stdout = _normalize_bytes(base64.b64decode(baseline.stdout_b64), case.normalization)
        c_stdout = _normalize_bytes(base64.b64decode(candidate.stdout_b64), case.normalization)
        if b_stdout != c_stdout:
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="MISMATCH",
                reason="stdout bytes mismatch",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        b_stderr = _normalize_bytes(base64.b64decode(baseline.stderr_b64), case.normalization, is_stderr=True)
        c_stderr = _normalize_bytes(base64.b64decode(candidate.stderr_b64), case.normalization, is_stderr=True)
        if b_stderr != c_stderr:
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="MISMATCH",
                reason="stderr bytes mismatch",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        # File creation / modification / deletion diff.
        b_files = {c.path: (c.kind, c.after_sha256) for c in baseline.file_changes}
        c_files = {c.path: (c.kind, c.after_sha256) for c in candidate.file_changes}
        if b_files != c_files:
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="MISMATCH",
                reason=f"filesystem side-effect mismatch (baseline={sorted(b_files)}, candidate={sorted(c_files)})",
                obligation_ids=list(case.obligation_ids),
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        path_state, verified, path_reason = _verify_native_execution(
            expected_path=case.expected_path,
            native_calls=candidate.native_calls,
            fallback_calls=candidate.fallback_calls,
            loaded_binaries=candidate.loaded_binaries,
            symbol_entries=candidate.symbol_entries,
            artifact=artifact,
        )
        if path_state == "VIOLATION":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="NATIVE_PATH_VIOLATION",
                reason=path_reason,
                obligation_ids=list(case.obligation_ids),
                native_verified=False,
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )
        if path_state == "UNCONFIRMED":
            return CaseOutcome(
                case_id=case.case_id,
                scenario_id=case.scenario_id,
                kind="integration",
                expected_path=case.expected_path,
                status="UNCONFIRMED_PATH",
                reason=path_reason,
                obligation_ids=list(case.obligation_ids),
                native_verified=False,
                baseline_summary=base_summary,
                candidate_summary=cand_summary,
            )

        return CaseOutcome(
            case_id=case.case_id,
            scenario_id=case.scenario_id,
            kind="integration",
            expected_path=case.expected_path,
            status="MATCH",
            reason=f"matched ({path_reason})",
            obligation_ids=list(case.obligation_ids),
            native_verified=verified,
            baseline_summary=base_summary,
            candidate_summary=cand_summary,
        )
