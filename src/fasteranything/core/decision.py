"""Freeze a selection before consulting independent behavioral or timing results."""

from collections.abc import Mapping, Sequence
from math import isfinite
from typing import Any


def freeze(metrics: Mapping[str, Any], candidate_ids: Sequence[str], fingerprint: str,
           ranking_uncertain: bool) -> dict[str, Any]:
    """One predeclared objective, with a deterministic identifier tie-break."""
    if not fingerprint or not candidate_ids or set(metrics) != {"baseline", *candidate_ids}:
        raise ValueError("selection requires one PC and the complete comparison set")
    times = {key: row["workload_median_ns"] for key, row in metrics.items()}
    if any(isinstance(t, bool) or not isfinite(t) or t <= 0 for t in times.values()):
        raise ValueError("invalid whole-workload median")
    selected = min(candidate_ids, key=lambda c: (times[c], c))
    tied = sum(times[c] == times[selected] for c in candidate_ids) > 1
    return {"candidate_id": selected, "environment_fingerprint": fingerprint,
            "ranking_uncertain": ranking_uncertain or tied, "selection_medians_ns": times,
            "objective": "workload_median_ns", "tie_break": "candidate_id"}


def confirm(frozen: Mapping[str, Any], metrics: Mapping[str, Any], fingerprint: str, *,
            threshold: float, fixture: bool = False) -> dict[str, Any]:
    """The benchmark module owns interval estimation, the core owns adoption."""
    candidate = frozen["candidate_id"]
    if not fingerprint or fingerprint != frozen["environment_fingerprint"]:
        raise ValueError("evaluation PC fingerprint changed")
    if set(metrics) != {"baseline", candidate}:
        raise ValueError("independent confirmation must contain only the frozen pair")
    row = metrics[candidate]
    interval = row.get("workload_ci95")
    outcome = "INCONCLUSIVE"
    if not isfinite(threshold) or threshold <= 0:
        raise ValueError("invalid improvement threshold")
    if interval is not None:
        lower, upper = interval
        if not (isfinite(lower) and isfinite(upper) and 0 < lower <= upper):
            raise ValueError("invalid workload confidence interval")
        if row["sufficient_samples"]:
            if lower >= threshold:
                outcome = "IMPROVED"
            elif upper < threshold:
                outcome = "BASELINE_RETAINED"
    function = row.get("function_ci95")
    return {**frozen, "threshold": threshold, "workload_ci95": interval, "function_ci95": function,
            "sufficient_samples": row["sufficient_samples"],
            "partial_function_gain": bool(outcome == "BASELINE_RETAINED" and function
                                          and function[0] >= threshold),
            "fixture": fixture, "outcome": "INCONCLUSIVE" if fixture else outcome,
            "simulated_outcome": outcome if fixture else None,
            "improvement_confirmed": not fixture and outcome == "IMPROVED"}
