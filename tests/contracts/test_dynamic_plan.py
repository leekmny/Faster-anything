"""Exercise the dynamic module's two ways of obtaining a fixed test plan."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from fasteranything.contracts.canonical import (
    IntegrityError,
    compute_request_sha256,
    load_strict_json,
)
from fasteranything.contracts.envelopes import validate_request, validate_response
from fasteranything.contracts.models import SemanticContract
from fasteranything.contracts.transitions import validate_dynamic_prepare_to_run


CORPUS = Path(__file__).resolve().parents[2] / "fixtures" / "contracts"


def fixture(name):
    return load_strict_json((CORPUS / f"{name}.json").read_bytes())


def signed(request):
    request["request_sha256"] = compute_request_sha256(request)
    return request


def test_prepare_supplies_plan_for_run_without_issuing_behavior_verdict():
    prepare = validate_request("dynamic", fixture("dynamic.prepare.request"))
    prepared = validate_response("dynamic", prepare, fixture("dynamic.prepare.response"))
    assert prepare.test_plan_sha256 is None and prepared.test_plan_sha256 is None
    assert prepared.status == "INDETERMINATE" and not prepared.is_live_success
    plan = prepared.payload["test_plan"]
    digest = compute_request_sha256(plan)
    assert prepared.payload["test_plan_sha256"] == digest

    run = validate_request("dynamic", fixture("dynamic.request"))
    assert run.payload["test_plan"] == plan and run.test_plan_sha256 == digest
    assert run.candidate_id == prepare.candidate_id
    assert run.payload["obligation_ids"] == prepare.payload["obligation_ids"]
    result = validate_response("dynamic", run, fixture("dynamic.response"))
    assert result.status == "PASS" and result.fixture and not result.is_live_success


@pytest.mark.parametrize("status", ["PASS", "FAIL"])
def test_prepare_rejects_behavior_verdict(status):
    request = validate_request("dynamic", fixture("dynamic.prepare.request"))
    response = fixture("dynamic.prepare.response")
    response["status"] = status
    with pytest.raises(ValueError):
        validate_response("dynamic", request, response)


@pytest.mark.parametrize("observation", ["passed_scenario_ids", "counterexamples", "obligations"])
def test_prepare_rejects_observed_cases(observation):
    request = validate_request("dynamic", fixture("dynamic.prepare.request"))
    response = fixture("dynamic.prepare.response")
    response["payload"][observation] = ["unexecuted-scenario"]
    with pytest.raises(ValueError):
        validate_response("dynamic", request, response)


def test_prepare_result_and_run_request_verify_contents_against_plan_digest():
    prepare = validate_request("dynamic", fixture("dynamic.prepare.request"))
    response = fixture("dynamic.prepare.response")
    response["payload"]["test_plan"]["scenarios"].append("another-case")
    with pytest.raises(IntegrityError):
        validate_response("dynamic", prepare, response)

    run = fixture("dynamic.request")
    run["payload"]["test_plan"]["scenarios"].append("another-case")
    with pytest.raises(IntegrityError):
        validate_request("dynamic", signed(run))


@pytest.mark.parametrize("changed", ["plan", "obligations", "artifact", "phase"])
def test_resigned_run_must_match_the_saved_prepare_exchange(changed):
    prepare = fixture("dynamic.prepare.request")
    prepared = fixture("dynamic.prepare.response")
    run = fixture("dynamic.request")
    with pytest.raises(ValueError, match="fixture"):
        validate_dynamic_prepare_to_run(prepare, prepared, run)
    bound = validate_dynamic_prepare_to_run(prepare, prepared, run, allow_fixture=True)
    assert bound.test_plan_sha256 == prepared["payload"]["test_plan_sha256"]

    payload = run["payload"]
    if changed == "plan":
        payload["test_plan"]["scenarios"].append("unapproved-case")
        run["test_plan_sha256"] = compute_request_sha256(payload["test_plan"])
    elif changed == "obligations":
        payload["obligation_ids"].append("unapproved-obligation")
    elif changed == "artifact":
        payload["artifact"]["binary"]["sha256"] = "0" * 64
    else:
        payload["phase"] = (
            "public_repair" if payload["phase"] == "final_confirmation" else "final_confirmation"
        )
    validate_request("dynamic", signed(run))
    with pytest.raises(IntegrityError):
        validate_dynamic_prepare_to_run(prepare, prepared, run, allow_fixture=True)


def test_caller_can_supply_a_fixed_plan_without_prepare():
    run = fixture("dynamic.request")
    plan = run["payload"]["test_plan"]
    plan["plan_id"] = "caller-supplied"
    run["test_plan_sha256"] = compute_request_sha256(plan)
    request = validate_request("dynamic", signed(run))
    response = fixture("dynamic.response")
    # The prior response belongs to a different request even though scenarios match.
    with pytest.raises(IntegrityError):
        validate_response("dynamic", request, response)
    response.update(
        test_plan_sha256=request.test_plan_sha256, request_sha256=request.request_sha256
    )
    assert (
        validate_response("dynamic", request, response).test_plan_sha256 == run["test_plan_sha256"]
    )


@pytest.mark.parametrize(
    "key",
    [
        "integer_range",
        "intermediate_overflow",
        "float_abs_tol",
        "float_rel_tol",
        "nonfinite_policy",
        "bool_int_policy",
        "bytes_str_policy",
        "exception_policy",
        "mutation_policy",
        "alias_policy",
    ],
)
def test_semantic_contract_requires_explicit_policy_for_each_observable(key):
    policy = fixture("dynamic.request")["payload"]["semantic_contract"]
    del policy[key]
    with pytest.raises(ValidationError) as error:
        SemanticContract.model_validate(policy)
    assert any(e["type"] == "missing" and e["loc"] == (key,) for e in error.value.errors())


@pytest.mark.parametrize(
    ("key", "bad_value"),
    [
        ("integer_range", [100, -100]),
        ("integer_range", [True, 5]),
        ("float_abs_tol", -0.01),
        ("float_rel_tol", float("nan")),
    ],
)
def test_semantic_numeric_policy_rejects_invalid_bounds(key, bad_value):
    policy = fixture("dynamic.request")["payload"]["semantic_contract"]
    policy[key] = bad_value
    with pytest.raises(ValidationError):
        SemanticContract.model_validate(policy)


def test_changing_semantics_requires_new_contract_digest():
    run = fixture("dynamic.request")
    policy = run["payload"]["semantic_contract"]
    policy["float_abs_tol"] = 0.1 if policy["float_abs_tol"] != 0.1 else 0.2
    with pytest.raises(IntegrityError):
        validate_request("dynamic", signed(run))
    run["semantic_contract_sha256"] = compute_request_sha256(policy)
    assert (
        validate_request("dynamic", signed(run)).semantic_contract_sha256
        == run["semantic_contract_sha256"]
    )
