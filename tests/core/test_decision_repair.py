import pytest

from fasteranything.core.decision import confirm, freeze
from fasteranything.core.repair import Policy, RepairQueue


def metric(median, interval=(1.0, 1.2), enough=True, function_ci=None):
    return {"workload_median_ns": median, "workload_ci95": interval,
            "sufficient_samples": enough, "function_ci95": function_ci}


def test_freeze_uses_entire_workload_and_stable_tiebreak():
    metrics = {"baseline": metric(1000), "b": metric(800), "a": metric(800)}
    frozen = freeze(metrics, ["b", "a"], "same-pc", False)
    assert frozen["candidate_id"] == "a"
    assert frozen["ranking_uncertain"] is True
    with pytest.raises(ValueError):
        freeze(metrics, ["a", "missing"], "same-pc", False)


@pytest.mark.parametrize(("interval", "enough", "expected"), [
    ((1.10, 1.20), True, "IMPROVED"), ((1.01, 1.07), True, "BASELINE_RETAINED"),
    ((1.02, 1.22), True, "INCONCLUSIVE"), ((1.01, 1.10), True, "INCONCLUSIVE"),
    ((1.12, 1.2), False, "INCONCLUSIVE"), (None, False, "INCONCLUSIVE"),
])
def test_independent_ci_and_partial_function_gain(interval, enough, expected):
    frozen = {"candidate_id": "a", "environment_fingerprint": "same-pc", "ranking_uncertain": True}
    row = metric(910, interval, enough, (1.3, 1.7))
    decision = confirm(frozen, {"baseline": metric(1000), "a": row}, "same-pc", threshold=1.10)
    assert decision["outcome"] == expected and decision["candidate_id"] == "a"
    assert decision["partial_function_gain"] is (expected == "BASELINE_RETAINED")
    with pytest.raises(ValueError, match="fingerprint"):
        confirm(frozen, {"baseline": metric(1000), "a": row}, "other-pc", threshold=1.10)


def test_fixture_never_publishes_a_measured_speedup():
    frozen = freeze({"baseline": metric(100), "a": metric(50)}, ["a"], "pc", False)
    result = confirm(frozen, {"baseline": metric(100), "a": metric(50, (1.8, 2.1))},
                     "pc", threshold=1.1, fixture=True)
    assert result["outcome"] == "INCONCLUSIVE" and result["simulated_outcome"] == "IMPROVED"


def test_fairness_dedup_and_repeated_errors_survive_serialization():
    policy = Policy(initial_per_language=1, max_repairs=3, max_model_calls=4)
    queue = RepairQueue.new([("f", "Rust"), ("f", "Go"), ("f", "C++")], policy)
    first = queue.reserve()
    assert first["language"] == "Rust"
    assert queue.register_source(first, "same source")
    assert queue.failure(first, "compile_error", {"code": "E0308"}) == "scheduled"
    queue = RepairQueue(policy, queue.data)
    assert queue.reserve()["language"] == "Go"
    assert queue.reserve()["language"] == "C++"
    again = queue.reserve()
    assert again["language"] == "Rust" and again["repair"] == 1
    assert not queue.register_source(again, "same source")
    assert queue.failure(again, "compile_error", {"code": "E0308"}) == "repeated_error"
    assert queue.reserve() is None


@pytest.mark.parametrize("kind", ["provider_error", "infrastructure_error"])
def test_non_code_failures_do_not_schedule_repairs(kind):
    queue = RepairQueue.new([("f", "Go")], Policy(initial_per_language=2))
    attempt = queue.reserve()
    assert queue.failure(attempt, kind, {"code": "unavailable"}) == kind
    assert queue.reserve() is None
