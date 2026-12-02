"""Comparator policy and tagged_codec vector tests."""

from __future__ import annotations

import base64
from pathlib import Path

from fasteranything.contracts.canonical import load_strict_json
from fasteranything.contracts.models import CandidateArtifact, FileDigest, SemanticContract, SourceSnapshot
from fasteranything.contracts.tagged_codec import decode, encode
from fasteranything.dynamic.comparator import Comparator
from fasteranything.dynamic.models import (
    FileChange,
    FunctionCaseSpec,
    IntegrationCaseSpec,
    IntegrationNormalization,
    ObservedCall,
    ObservedProcess,
)

from ._helpers import build_semantic_contract

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "contracts"


def _dummy_artifact() -> CandidateArtifact:
    fd = FileDigest(path="a.txt", sha256="a" * 64)
    bin_fd = FileDigest(path="bin.dll", sha256="b" * 64)
    return CandidateArtifact(
        candidate_id="cand",
        candidate_manifest=SourceSnapshot(files=[fd, bin_fd]),
        wrapper=fd,
        build=fd,
        binary=bin_fd,
    )


def _fn_case(expected_path: str = "native") -> FunctionCaseSpec:
    return FunctionCaseSpec(
        case_id="c-1",
        scenario_id="s-1",
        source="manual",
        expected_path=expected_path,  # type: ignore[arg-type]
        module_path="main.py",
        function="f",
        args=[],
        kwargs={},
        input_sha256="0" * 64,
    )


def _obs(value: object, *, mutated: bool = False, ret_alias: bool = False, arg_alias_ok: bool = True) -> ObservedCall:
    return ObservedCall(
        status="RETURNED",
        value=encode(value),
        mutated=mutated,
        return_aliases_input=ret_alias,
        arg_aliases_preserved=arg_alias_ok,
        native_calls=1,
        fallback_calls=0,
        loaded_binaries=[FileDigest(path="bin.dll", sha256="b" * 64)],
        symbol_entries=["bin.dll:sym"],
        elapsed_ns=10,
    )


def test_tagged_vectors_round_trip_and_compare_equal():
    vectors = load_strict_json((FIXTURES / "tagged_vectors.json").read_bytes())
    decoded = decode(vectors)
    re_encoded = encode(decoded)
    assert re_encoded == vectors

    comp = Comparator()
    contract = SemanticContract.model_validate(
        build_semantic_contract(
            nonfinite_policy="equal_nan and signed_zero strict",
            float_abs_tol=0.0,
            float_rel_tol=0.0,
        )
    )
    out = comp.compare_function_case(
        case=_fn_case(),
        baseline=_obs(decoded),
        candidate=_obs(decoded),
        contract=contract,
        artifact=_dummy_artifact(),
    )
    assert out.status == "MATCH"


def test_bool_int_and_bytes_str_and_signed_zero_policies():
    comp = Comparator()
    strict_contract = SemanticContract.model_validate(
        build_semantic_contract(
            nonfinite_policy="strict signed_zero -0.0",
            bool_int_policy="Exclude booleans from integers.",
            bytes_str_policy="Distinguish bytes and str.",
        )
    )
    art = _dummy_artifact()
    case = _fn_case()

    # True vs 1 must fail under strict bool_int_policy.
    assert (
        comp.compare_function_case(
            case=case, baseline=_obs(1), candidate=_obs(True), contract=strict_contract, artifact=art
        ).status
        == "MISMATCH"
    )
    # b"abc" vs "abc" must fail under strict bytes_str_policy.
    assert (
        comp.compare_function_case(
            case=case, baseline=_obs(b"abc"), candidate=_obs("abc"), contract=strict_contract, artifact=art
        ).status
        == "MISMATCH"
    )
    # -0.0 vs +0.0 must fail when signed_zero policy is strict.
    assert (
        comp.compare_function_case(
            case=case, baseline=_obs(-0.0), candidate=_obs(0.0), contract=strict_contract, artifact=art
        ).status
        == "MISMATCH"
    )
    # NaN vs NaN fails unless equal_nan policy allows it.
    assert (
        comp.compare_function_case(
            case=case, baseline=_obs(float("nan")), candidate=_obs(float("nan")), contract=strict_contract, artifact=art
        ).status
        == "MISMATCH"
    )
    nan_ok_contract = SemanticContract.model_validate(build_semantic_contract(nonfinite_policy="equal_nan"))
    assert (
        comp.compare_function_case(
            case=case, baseline=_obs(float("nan")), candidate=_obs(float("nan")), contract=nan_ok_contract, artifact=art
        ).status
        == "MATCH"
    )


def test_mutation_alias_and_exception_comparison():
    comp = Comparator()
    contract = SemanticContract.model_validate(build_semantic_contract())
    art = _dummy_artifact()
    case = _fn_case()

    assert (
        comp.compare_function_case(
            case=case,
            baseline=_obs(1),
            candidate=_obs(1, mutated=True),
            contract=contract,
            artifact=art,
        ).status
        == "MISMATCH"
    )
    assert (
        comp.compare_function_case(
            case=case,
            baseline=_obs([1], ret_alias=False),
            candidate=_obs([1], ret_alias=True),
            contract=contract,
            artifact=art,
        ).status
        == "MISMATCH"
    )
    assert (
        comp.compare_function_case(
            case=case,
            baseline=_obs(1),
            candidate=_obs(1, arg_alias_ok=False),
            contract=contract,
            artifact=art,
        ).status
        == "MISMATCH"
    )

    exc_base = ObservedCall(status="RAISED", exception_type="ValueError", elapsed_ns=5)
    exc_cand_same = ObservedCall(
        status="RAISED",
        exception_type="ValueError",
        native_calls=0,
        fallback_calls=1,
        elapsed_ns=5,
    )
    exc_cand_diff = ObservedCall(status="RAISED", exception_type="TypeError", elapsed_ns=5)
    assert (
        comp.compare_function_case(
            case=_fn_case("fallback_or_guard"),
            baseline=exc_base,
            candidate=exc_cand_same,
            contract=contract,
            artifact=art,
        ).status
        == "MATCH"
    )
    assert (
        comp.compare_function_case(
            case=_fn_case("fallback_or_guard"),
            baseline=exc_base,
            candidate=exc_cand_diff,
            contract=contract,
            artifact=art,
        ).status
        == "MISMATCH"
    )


def test_integration_normalization_and_file_diff():
    comp = Comparator()
    art = _dummy_artifact()
    case = IntegrationCaseSpec(
        case_id="int-1",
        scenario_id="cli",
        source="manual",
        expected_path="native",
        entrypoint="main.py",
        target_module_path="main.py",
        target_function="f",
        argv=["main.py"],
        normalization=IntegrationNormalization(normalize_json=True),
        input_sha256="0" * 64,
    )
    base = ObservedProcess(
        status="COMPLETED",
        returncode=0,
        stdout_b64=base64.b64encode(b'{"b": 2, "a": 1}\n').decode("ascii"),
        file_changes=[FileChange(path="out.txt", kind="created", after_sha256="c" * 64)],
    )
    cand_ok = ObservedProcess(
        status="COMPLETED",
        returncode=0,
        stdout_b64=base64.b64encode(b'{"a":1,"b":2}').decode("ascii"),
        file_changes=[FileChange(path="out.txt", kind="created", after_sha256="c" * 64)],
        native_calls=1,
        fallback_calls=0,
        loaded_binaries=[FileDigest(path="bin.dll", sha256="b" * 64)],
        symbol_entries=["bin.dll:sym"],
    )
    cand_missing_file = cand_ok.model_copy(update={"file_changes": []})
    assert comp.compare_integration_case(case=case, baseline=base, candidate=cand_ok, artifact=art).status == "MATCH"
    assert (
        comp.compare_integration_case(
            case=case, baseline=base, candidate=cand_missing_file, artifact=art
        ).status
        == "MISMATCH"
    )
