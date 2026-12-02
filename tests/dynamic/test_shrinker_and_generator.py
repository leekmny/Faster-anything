"""Tests for deterministic plan generation, phase separation, and child-plan shrinking."""

from __future__ import annotations

from fasteranything.contracts.envelopes import validate_request
from fasteranything.dynamic import BudgetConfig, TestGenerator, evaluate_dynamic

from ._helpers import build_semantic_contract, make_candidate_artifact, make_dynamic_request


def test_generator_deterministic_and_phase_distinct(tmp_path):
    (tmp_path / "main.py").write_text("def sum_half_floor(xs):\n    return sum(x // 2 for x in xs)\n", encoding="utf-8")
    (tmp_path / "w.py").write_text("def sum_half_floor(xs):\n    return sum(x // 2 for x in xs)\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    (tmp_path / "bin.txt").write_text("bin", encoding="utf-8")
    artifact = make_candidate_artifact(
        tmp_path, candidate_id="c1", wrapper_rel="w.py", build_rel="b.txt", binary_rel="bin.txt"
    )
    contract = build_semantic_contract()

    pub_req = validate_request(
        "dynamic",
        make_dynamic_request(
            tmp_path,
            source_files=["main.py"],
            semantic_contract=contract,
            artifact=artifact,
            obligation_ids=["negative-floor"],
            phase="public_repair",
            operation="prepare",
        ),
    )
    conf_req = validate_request(
        "dynamic",
        make_dynamic_request(
            tmp_path,
            source_files=["main.py"],
            semantic_contract=contract,
            artifact=artifact,
            obligation_ids=["negative-floor"],
            phase="final_confirmation",
            operation="prepare",
        ),
    )

    gen = TestGenerator()
    from fasteranything.contracts.envelopes import DynamicPrepareInput

    m1, p1 = gen.prepare_plan(
        tmp_path, pub_req, DynamicPrepareInput.model_validate(pub_req.payload), budget=BudgetConfig(function_budget=8)
    )
    m2, p2 = gen.prepare_plan(
        tmp_path, pub_req, DynamicPrepareInput.model_validate(pub_req.payload), budget=BudgetConfig(function_budget=8)
    )
    assert m1 == m2 and p1 == p2

    _, p_conf = gen.prepare_plan(
        tmp_path, conf_req, DynamicPrepareInput.model_validate(conf_req.payload), budget=BudgetConfig(function_budget=8)
    )
    assert p_conf.seed != p1.seed
    assert p_conf.test_plan_sha256 != p1.test_plan_sha256
    assert {c.input_sha256 for c in p_conf.function_cases} != {c.input_sha256 for c in p1.function_cases}
    assert p1.obligation_to_cases["negative-floor"]


def test_shrinker_minimizes_long_list_in_child_plan_without_altering_parent_denominator(tmp_path):
    (tmp_path / "main.py").write_text(
        "def sum_half_floor(xs):\n"
        "    if type(xs) is not list:\n"
        "        raise ValueError('bad')\n"
        "    return sum(x // 2 for x in xs)\n",
        encoding="utf-8",
    )
    (tmp_path / "w.py").write_text(
        "def sum_half_floor(xs):\n"
        "    if type(xs) is not list:\n"
        "        raise ValueError('bad')\n"
        "    return sum(int(x / 2) for x in xs)\n",
        encoding="utf-8",
    )
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    (tmp_path / "bin.txt").write_text("bin", encoding="utf-8")
    artifact = make_candidate_artifact(
        tmp_path, candidate_id="c-trunc", wrapper_rel="w.py", build_rel="b.txt", binary_rel="bin.txt"
    )
    contract = build_semantic_contract(
        input_domain={
            "xs": "list[int]",
            "manual_cases": [
                {"args": [[10, 20, -3, 40, 50, 60]], "expected_path": "native", "obligation_ids": ["negative-floor"]}
            ],
        }
    )
    req = make_dynamic_request(
        tmp_path,
        source_files=["main.py"],
        semantic_contract=contract,
        artifact=artifact,
        obligation_ids=["negative-floor"],
        phase="public_repair",
        operation="run",
        test_plan={"plan_id": "shrink-parent", "scenarios": ["fn", "cli"]},
    )
    env = evaluate_dynamic(tmp_path, req, budget=BudgetConfig(function_budget=4, shrink_budget=25))
    assert env.status == "FAIL"
    fn_ce = next(item for item in env.payload["counterexamples"] if item["kind"] == "function")
    assert fn_ce["parent_plan_sha256"] == req["test_plan_sha256"]
    assert fn_ce["child_plan_sha256"] != req["test_plan_sha256"]
    minimized = fn_ce["minimized_input"]["args"][0]
    assert len(minimized) == 1 and minimized[0] < 0 and minimized[0] % 2 != 0


def test_intermittent_failure_marked_indeterminate(tmp_path):
    (tmp_path / "main.py").write_text(
        "def f(x):\n    return x\n",
        encoding="utf-8",
    )
    flag = tmp_path / "seen.txt"
    (tmp_path / "w.py").write_text(
        f"import pathlib\n"
        f"def f(x):\n"
        f"    p = pathlib.Path({str(flag)!r})\n"
        f"    if not p.exists():\n"
        f"        p.write_text('1')\n"
        f"        return x + 1\n"
        f"    return x\n",
        encoding="utf-8",
    )
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    (tmp_path / "bin.txt").write_text("bin", encoding="utf-8")
    artifact = make_candidate_artifact(
        tmp_path, candidate_id="c-flaky", wrapper_rel="w.py", build_rel="b.txt", binary_rel="bin.txt"
    )
    req = make_dynamic_request(
        tmp_path,
        requested_scope="f",
        source_files=["main.py"],
        semantic_contract=build_semantic_contract(
            input_domain={"x": "int", "manual_cases": [{"args": [5], "expected_path": "fallback_or_guard"}]}
        ),
        artifact=artifact,
        obligation_ids=[],
        phase="public_repair",
        operation="run",
    )
    env = evaluate_dynamic(tmp_path, req, budget=BudgetConfig(function_budget=2, shrink_budget=4))
    assert env.status == "INDETERMINATE"
