"""Deterministic Hypothesis-backed test generator and plan freezer."""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import random
from pathlib import Path
from typing import Any, cast

import hypothesis
from hypothesis import HealthCheck, Phase, settings, strategies as st
from pydantic import JsonValue

from fasteranything.contracts.canonical import canonical_bytes, compute_request_sha256, load_strict_json
from fasteranything.contracts.envelopes import DynamicInput, DynamicPrepareInput, RequestEnvelope
from fasteranything.contracts.models import ScenarioManifest, SemanticContract, SourceSnapshot
from fasteranything.contracts.tagged_codec import encode
from fasteranything.execution.paths import resolve_workspace_path

from .models import (
    GENERATOR_NAME,
    BudgetConfig,
    ExpectedPath,
    FunctionCaseSpec,
    IntegrationCaseSpec,
    IntegrationNormalization,
    MaterializedPlan,
)


def _hash_json(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _seed_from_request(
    phase: str,
    job_id: str,
    scope: str,
    source_sha: str,
    contract_sha: str,
    plan_id: str,
) -> int:
    digest = hashlib.sha256(
        f"{phase}:{job_id}:{scope}:{source_sha}:{contract_sha}:{plan_id}".encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], "big")


def _discover_python_targets(
    workspace: Path, snapshot: SourceSnapshot, requested_scope: str
) -> tuple[str, str, str]:
    """Safely inspect source_manifest via AST without importing any untrusted code."""
    py_files = [entry.path for entry in snapshot.files if entry.path.endswith(".py")]
    if not py_files:
        first = snapshot.files[0].path
        return first, first, requested_scope

    func_module: str | None = None
    cli_entrypoint: str | None = None
    for rel in py_files:
        path = resolve_workspace_path(workspace, rel)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == requested_scope:
                func_module = rel
            if isinstance(node, ast.If):
                # Detect `if __name__ == "__main__":`
                test = node.test
                if (
                    isinstance(test, ast.Compare)
                    and isinstance(test.left, ast.Name)
                    and test.left.id == "__name__"
                ):
                    cli_entrypoint = rel
    chosen_module = func_module or py_files[0]
    chosen_entry = cli_entrypoint or chosen_module
    return chosen_module, chosen_entry, requested_scope


def _hypothesis_samples(
    strategy: st.SearchStrategy[Any],
    *,
    seed: int,
    max_examples: int,
) -> tuple[list[Any], list[str]]:
    """Materialize concrete samples deterministically using Hypothesis."""
    collected: list[Any] = []
    seen_hashes: set[str] = set()
    diagnostics: list[str] = []
    filtered_warnings: list[str] = []

    @hypothesis.seed(seed)
    @hypothesis.given(strategy)
    @settings(
        database=None,
        max_examples=max_examples,
        phases=[Phase.explicit, Phase.reuse, Phase.generate],
        suppress_health_check=[
            HealthCheck.too_slow,
            HealthCheck.data_too_large,
            HealthCheck.filter_too_much,
        ],
        deadline=None,
    )
    def _collect(sample: Any) -> None:
        encoded = encode(sample)
        digest = _hash_json(encoded)
        if digest not in seen_hashes:
            seen_hashes.add(digest)
            collected.append(sample)

    try:
        _collect()
    except hypothesis.errors.Unsatisfiable:
        filtered_warnings.append("Hypothesis strategy became unsatisfiable; using boundary cases")
    if not collected:
        diagnostics.append("Hypothesis produced zero unique samples; boundary cases remain active")
    diagnostics.extend(filtered_warnings)
    return collected, diagnostics


def _parse_list_int_domain(contract: SemanticContract) -> tuple[int, int, int]:
    lower, upper = contract.integer_range
    lo = -100 if lower is None else int(lower)
    hi = 100 if upper is None else int(upper)
    raw_max = contract.input_domain.get("max_length", 64)
    max_len = int(raw_max) if isinstance(raw_max, int) and not isinstance(raw_max, bool) else 64
    return lo, hi, max(0, min(max_len, 4096))


def _bool_int_excluded(contract: SemanticContract) -> bool:
    policy = contract.bool_int_policy.casefold()
    return any(tok in policy for tok in ("exclude", "distinct", "reject", "strict", "not"))


def _build_function_cases(
    *,
    contract: SemanticContract,
    module_path: str,
    function_name: str,
    phase: str,
    seed: int,
    obligation_ids: list[str],
    budget: BudgetConfig,
) -> tuple[list[FunctionCaseSpec], list[str], list[str]]:
    """Synthesize manual, boundary, guard, and Hypothesis-generated function cases."""
    domain = contract.input_domain
    diagnostics: list[str] = []
    unsupported: list[str] = []
    cases: list[FunctionCaseSpec] = []
    seen_inputs: set[str] = set()
    rng = random.Random(seed)

    def add_case(
        prefix: str,
        source: str,
        expected_path: ExpectedPath,
        args: list[Any],
        kwargs: dict[str, Any] | None = None,
        case_obligations: list[str] | None = None,
        alias_groups: list[list[int]] | None = None,
    ) -> None:
        raw_kwargs = kwargs or {}
        enc_args = [encode(a) for a in args]
        enc_kwargs = {k: encode(v) for k, v in raw_kwargs.items()}
        payload = {"args": enc_args, "kwargs": enc_kwargs, "expected_path": expected_path}
        input_sha = _hash_json(payload)
        if input_sha in seen_inputs:
            return
        seen_inputs.add(input_sha)
        idx = len(cases) + 1
        cases.append(
            FunctionCaseSpec(
                case_id=f"{prefix}-{idx:03d}",
                scenario_id="function-differential",
                source=source,  # type: ignore[arg-type]
                expected_path=expected_path,
                obligation_ids=list(case_obligations or []),
                module_path=module_path,
                function=function_name,
                args=enc_args,
                kwargs=enc_kwargs,
                arg_alias_groups=alias_groups or [],
                input_sha256=input_sha,
            )
        )

    # Check for explicit unsupported resource markers in contract.
    if domain.get("requires_network") or domain.get("requires_external_db") or domain.get("realtime_io"):
        unsupported.append("Contract declares external network/DB/realtime resource that cannot be replayed")
        return cases, diagnostics, unsupported

    # Explicit manual seed cases in input_domain if provided.
    manual_cases = domain.get("manual_cases")
    if isinstance(manual_cases, list):
        for entry in manual_cases:
            if isinstance(entry, dict):
                raw_args = entry.get("args", [])
                raw_kwargs = entry.get("kwargs", {})
                obs = entry.get("obligation_ids", [])
                if isinstance(raw_args, list) and isinstance(raw_kwargs, dict):
                    raw_path = entry.get("expected_path", "native")
                    exp_path: ExpectedPath = (
                        cast(ExpectedPath, raw_path)
                        if raw_path in ("native", "fallback_or_guard", "any")
                        else "native"
                    )
                    add_case(
                        "manual",
                        "manual",
                        exp_path,
                        raw_args,
                        raw_kwargs,
                        [str(o) for o in obs] if isinstance(obs, list) else [],
                    )

    # Domain 1: list[int] (e.g. sum_half_floor).
    if domain.get("xs") == "list[int]":
        lo, hi, max_len = _parse_list_int_domain(contract)
        neg_obs = [oid for oid in obligation_ids if "neg" in oid.casefold() or "floor" in oid.casefold()]
        all_obs = list(obligation_ids)
        # Boundary & trap cases (public_repair vs final_confirmation variants).
        if phase == "public_repair":
            add_case("fn-empty", "boundary", "native", [[]], case_obligations=all_obs)
            add_case("fn-floor-trap", "boundary", "native", [[-3, 2]], case_obligations=neg_obs or all_obs)
            add_case("fn-bounds", "boundary", "native", [[lo, hi]], case_obligations=all_obs)
            add_case("fn-odd-neg", "boundary", "native", [[-1, -3, -5, 0, 1]], case_obligations=neg_obs or all_obs)
        else:
            # Independent confirmation variants distinct from public [-3, 2]
            add_case("fn-conf-empty", "confirmation_variant", "native", [[]], case_obligations=all_obs)
            add_case(
                "fn-conf-neg-odd",
                "confirmation_variant",
                "native",
                [[-7, 4, -1, 3]],
                case_obligations=neg_obs or all_obs,
            )
            add_case("fn-conf-bounds", "confirmation_variant", "native", [[lo, lo + 1, hi - 1, hi]], case_obligations=all_obs)
            add_case(
                "fn-conf-scale",
                "confirmation_variant",
                "native",
                [[rng.randint(lo, hi) for _ in range(min(64, max_len))]],
                case_obligations=all_obs,
            )

        # Guard / out-of-domain cases (expected to raise ValueError or fall back cleanly).
        if _bool_int_excluded(contract):
            add_case("fn-guard-bool", "guard", "fallback_or_guard", [[True]], case_obligations=all_obs)
            add_case("fn-guard-bool-false", "guard", "fallback_or_guard", [[False, 1]], case_obligations=all_obs)
        add_case("fn-guard-float", "guard", "fallback_or_guard", [[float(hi)]])
        add_case("fn-guard-oob-low", "guard", "fallback_or_guard", [[lo - 1]])
        add_case("fn-guard-oob-high", "guard", "fallback_or_guard", [[hi + 1]])
        add_case("fn-guard-tuple", "guard", "fallback_or_guard", [(1, 2)])
        if max_len < 4096 or phase == "final_confirmation":
            add_case("fn-guard-oversize", "guard", "fallback_or_guard", [[1] * (max_len + 1)])

        # Hypothesis-generated in-domain lists.
        gen_cap = min(max_len, 48 if phase == "public_repair" else 96)
        list_strategy = st.lists(st.integers(min_value=lo, max_value=hi), min_size=0, max_size=gen_cap)
        samples, hyp_diag = _hypothesis_samples(
            list_strategy, seed=seed, max_examples=max(4, budget.function_budget)
        )
        diagnostics.extend(hyp_diag)
        for sample in samples[: max(1, budget.function_budget)]:
            has_neg_odd = any(x < 0 and x % 2 != 0 for x in sample)
            hyp_obs: list[str] = (neg_obs or all_obs) if has_neg_odd else []
            add_case("fn-hyp", "hypothesis", "native", [sample], case_obligations=hyp_obs)

    # Domain 2: (data: bytes, rounds: int) (e.g. checksum).
    elif domain.get("data") == "bytes" and "rounds" in domain:
        lo_r, hi_r = contract.integer_range
        min_r = 0 if lo_r is None else max(0, int(lo_r))
        max_r = 8 if hi_r is None else min(int(hi_r), 12)
        if phase == "public_repair":
            add_case("fn-empty-bytes", "boundary", "native", [b"", 1], case_obligations=obligation_ids)
            add_case("fn-nul-bytes", "boundary", "native", [b"\x00\xff\xfe", 2], case_obligations=obligation_ids)
            add_case("fn-zero-rounds", "boundary", "native", [b"abc", min_r], case_obligations=obligation_ids)
        else:
            add_case("fn-conf-empty", "confirmation_variant", "native", [b"", 2], case_obligations=obligation_ids)
            add_case(
                "fn-conf-nonutf8",
                "confirmation_variant",
                "native",
                [b"\x80\xff\x00\x7f" * 7, max(1, min(3, max_r))],
                case_obligations=obligation_ids,
            )
        pair_strategy = st.tuples(
            st.binary(min_size=0, max_size=64),
            st.integers(min_value=min_r, max_value=max(min_r, max_r)),
        )
        samples, hyp_diag = _hypothesis_samples(
            pair_strategy, seed=seed, max_examples=max(4, budget.function_budget)
        )
        diagnostics.extend(hyp_diag)
        for data_val, rounds_val in samples[: max(1, budget.function_budget)]:
            add_case("fn-hyp", "hypothesis", "native", [data_val, rounds_val], case_obligations=obligation_ids)

    # Domain 3: (digest: bytes) (e.g. display_id).
    elif domain.get("digest") == "bytes":
        if phase == "public_repair":
            add_case("fn-digest-32", "boundary", "native", [hashlib.sha256(b"seed").digest()], case_obligations=obligation_ids)
            add_case("fn-digest-short", "boundary", "native", [b"\x00\x0f\xff"], case_obligations=obligation_ids)
            add_case("fn-digest-empty", "boundary", "native", [b""], case_obligations=obligation_ids)
        else:
            add_case(
                "fn-conf-digest",
                "confirmation_variant",
                "native",
                [hashlib.sha256(f"conf-{seed}".encode()).digest()],
                case_obligations=obligation_ids,
            )
            add_case("fn-conf-raw", "confirmation_variant", "native", [b"\xff\x00\xab\xcd\x01\x02\x03\x04\x99"], case_obligations=obligation_ids)
        bytes_strategy = st.binary(min_size=0, max_size=64)
        samples, hyp_diag = _hypothesis_samples(
            bytes_strategy, seed=seed, max_examples=max(4, budget.function_budget)
        )
        diagnostics.extend(hyp_diag)
        for digest_val in samples[: max(1, budget.function_budget)]:
            add_case("fn-hyp", "hypothesis", "native", [digest_val], case_obligations=obligation_ids)

    # Generic fallback domain generator from contract parameters / types.
    else:
        lo_g, hi_g = contract.integer_range
        lo_i = -1000 if lo_g is None else int(lo_g)
        hi_i = 1000 if hi_g is None else int(hi_g)
        param_types = [
            (k, v)
            for k, v in domain.items()
            if isinstance(v, str) and k not in {"note", "description"}
        ]
        if not param_types:
            add_case("fn-default", "boundary", "native", [[]], case_obligations=obligation_ids)
        else:
            strats: list[st.SearchStrategy[Any]] = []
            boundary_args: list[Any] = []
            for _, ptype in param_types:
                if ptype == "int":
                    strats.append(st.integers(min_value=lo_i, max_value=hi_i))
                    boundary_args.append(lo_i if phase == "public_repair" else hi_i)
                elif ptype == "float":
                    strats.append(st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False))
                    boundary_args.append(-0.0)
                elif ptype == "bytes":
                    strats.append(st.binary(min_size=0, max_size=64))
                    boundary_args.append(b"\x00\xff")
                elif ptype == "str":
                    strats.append(st.text(min_size=0, max_size=32))
                    boundary_args.append("한글_test")
                elif ptype == "list[int]":
                    strats.append(st.lists(st.integers(min_value=lo_i, max_value=hi_i), max_size=24))
                    boundary_args.append([lo_i, -1, 0, 1, hi_i])
                elif ptype == "list[float]":
                    strats.append(
                        st.lists(
                            st.floats(min_value=-1e4, max_value=1e4, allow_nan=False, allow_infinity=False),
                            max_size=24,
                        )
                    )
                    boundary_args.append([-0.0, 1.5])
                else:
                    unsupported.append(f"Unsupported input_domain parameter type: {ptype}")
                    return cases, diagnostics, unsupported
            add_case("fn-boundary", "boundary", "native", boundary_args, case_obligations=obligation_ids)
            samples, hyp_diag = _hypothesis_samples(
                st.tuples(*strats), seed=seed, max_examples=max(4, budget.function_budget)
            )
            diagnostics.extend(hyp_diag)
            for item in samples[: max(1, budget.function_budget)]:
                add_case("fn-hyp", "hypothesis", "native", list(item), case_obligations=obligation_ids)

    return cases, diagnostics, unsupported


def _build_integration_cases(
    *,
    workspace: Path,
    contract: SemanticContract,
    entrypoint: str,
    target_module_path: str,
    target_function: str,
    phase: str,
    seed: int,
    obligation_ids: list[str],
) -> list[IntegrationCaseSpec]:
    """Synthesize full Python workload CLI regression cases."""
    cases: list[IntegrationCaseSpec] = []
    entry_dir = Path(entrypoint).parent

    def _resolve_rel(name: str) -> Path | None:
        candidate = (workspace / entry_dir / name) if str(entry_dir) != "." else (workspace / name)
        return candidate if candidate.is_file() else None

    # Check if explicit cli_cases exist in semantic_contract.input_domain.
    explicit_cli = contract.input_domain.get("cli_cases")
    if isinstance(explicit_cli, list):
        for idx, item in enumerate(explicit_cli, start=1):
            if not isinstance(item, dict):
                continue
            argv = item.get("argv", [entrypoint])
            if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
                continue
            stdin_raw = item.get("stdin", "")
            stdin_b64 = base64.b64encode(str(stdin_raw).encode("utf-8")).decode("ascii")
            staged = item.get("staged_files", {})
            norm = IntegrationNormalization.model_validate(item.get("normalization", {}))
            payload = {"argv": argv, "stdin_b64": stdin_b64, "staged": staged}
            raw_exp = item.get("expected_path", "native")
            int_exp_path: ExpectedPath = (
                cast(ExpectedPath, raw_exp)
                if raw_exp in ("native", "fallback_or_guard", "any")
                else "native"
            )
            cases.append(
                IntegrationCaseSpec(
                    case_id=f"int-explicit-{idx:03d}",
                    scenario_id="integration-cli",
                    source="manual",
                    expected_path=int_exp_path,
                    obligation_ids=list(obligation_ids),
                    entrypoint=entrypoint,
                    target_module_path=target_module_path,
                    target_function=target_function,
                    argv=[str(a) for a in argv],
                    stdin_b64=stdin_b64,
                    staged_files={str(k): str(v) for k, v in staged.items()} if isinstance(staged, dict) else {},
                    normalization=norm,
                    expected_nonzero_exit=bool(item.get("expected_nonzero_exit", False)),
                    input_sha256=_hash_json(payload),
                )
            )
        if cases:
            return cases

    domain = contract.input_domain
    norm = IntegrationNormalization(normalize_temp_paths=True)

    # Golden/standard JSON-input CLI workloads.
    if domain.get("xs") == "list[int]":
        lo, hi, _ = _parse_list_int_domain(contract)
        staged_name = "_fa_dynamic_cli_input.json"
        if phase == "public_repair":
            input_file = _resolve_rel("input.json")
            cli_xs = (
                load_strict_json(input_file.read_bytes())
                if input_file is not None
                else [-3, 2]
            )
            source = "workspace_input" if input_file is not None else "generated_cli"
        else:
            # Independent confirmation input (never identical to public [-3, 2])
            rng = random.Random(seed ^ 0x5A5A)
            cli_xs = [-5, 4, -1, rng.randint(lo, hi), rng.randint(lo, hi)]
            source = "confirmation_variant"
        staged_floor: dict[str, str] = {staged_name: json.dumps(cli_xs)}
        argv_cli: list[str] = [entrypoint, staged_name]
        cases.append(
            IntegrationCaseSpec(
                case_id="int-cli-001",
                scenario_id="integration-cli",
                source=source,  # type: ignore[arg-type]
                expected_path="native",
                obligation_ids=list(obligation_ids),
                entrypoint=entrypoint,
                target_module_path=target_module_path,
                target_function=target_function,
                argv=argv_cli,
                staged_files=staged_floor,
                normalization=norm,
                input_sha256=_hash_json({"argv": argv_cli, "staged": staged_floor}),
            )
        )
    elif domain.get("data") == "bytes" and "rounds" in domain:
        staged_name = "_fa_dynamic_compute_input.json"
        conf_file = _resolve_rel("confirmation.json") if phase == "final_confirmation" else _resolve_rel("input.json")
        if conf_file is not None:
            spec_obj = load_strict_json(conf_file.read_bytes())
            source = "workspace_input"
        else:
            spec_obj = {
                "pattern_hex": "deadbeef" if phase == "final_confirmation" else "01020304",
                "repeat_pattern": 8 if phase == "final_confirmation" else 4,
                "rounds": [1, 3] if phase == "final_confirmation" else [1, 2],
            }
            source = "generated_cli"
        staged_compute: dict[str, str] = {staged_name: json.dumps(spec_obj)}
        argv_compute: list[str] = [entrypoint, staged_name]
        cases.append(
            IntegrationCaseSpec(
                case_id="int-cli-001",
                scenario_id="integration-cli",
                source=source,  # type: ignore[arg-type]
                expected_path="native",
                obligation_ids=list(obligation_ids),
                entrypoint=entrypoint,
                target_module_path=target_module_path,
                target_function=target_function,
                argv=argv_compute,
                staged_files=staged_compute,
                normalization=norm,
                input_sha256=_hash_json({"argv": argv_compute, "staged": staged_compute}),
            )
        )
    elif domain.get("digest") == "bytes":
        staged_name = "_fa_dynamic_control_input.json"
        sample_name = "_fa_dynamic_sample.txt"
        input_file = _resolve_rel("input.json")
        sample_file = _resolve_rel("sample.txt")
        if phase == "public_repair" and input_file is not None and sample_file is not None:
            argv_ctrl: list[str] = [entrypoint, input_file.relative_to(workspace).as_posix()]
            staged_ctrl: dict[str, str] = {}
            source = "workspace_input"
        else:
            spec_obj = {"file": sample_name, "copies": 3, "rounds": 2}
            staged_ctrl = {
                staged_name: json.dumps(spec_obj),
                sample_name: f"fasteranything-{phase}-{seed}\n",
            }
            argv_ctrl = [entrypoint, staged_name]
            source = "confirmation_variant" if phase == "final_confirmation" else "generated_cli"
        cases.append(
            IntegrationCaseSpec(
                case_id="int-cli-001",
                scenario_id="integration-cli",
                source=source,  # type: ignore[arg-type]
                expected_path="native",
                obligation_ids=list(obligation_ids),
                entrypoint=entrypoint,
                target_module_path=target_module_path,
                target_function=target_function,
                argv=argv_ctrl,
                staged_files=staged_ctrl,
                normalization=norm,
                input_sha256=_hash_json({"argv": argv_ctrl, "staged": staged_ctrl}),
            )
        )
    else:
        argv_default: list[str] = [entrypoint]
        cases.append(
            IntegrationCaseSpec(
                case_id="int-cli-001",
                scenario_id="integration-cli",
                source="generated_cli",
                expected_path="native",
                obligation_ids=list(obligation_ids),
                entrypoint=entrypoint,
                target_module_path=target_module_path,
                target_function=target_function,
                argv=argv_default,
                normalization=norm,
                input_sha256=_hash_json({"argv": argv_default}),
            )
        )
    return cases


def _bind_scenarios(
    scenarios: list[str],
    function_cases: list[FunctionCaseSpec],
    integration_cases: list[IntegrationCaseSpec],
    obligation_ids: list[str],
) -> tuple[list[FunctionCaseSpec], list[IntegrationCaseSpec], dict[str, list[str]], list[str]]:
    """Bind cases to required scenario IDs and map obligations deterministically."""
    diagnostics: list[str] = []
    if not scenarios:
        raise ValueError("test_plan must declare at least one scenario")
    if len(set(scenarios)) != len(scenarios):
        raise ValueError("duplicate scenario ID in test_plan")

    if len(scenarios) == 1:
        fn_scenarios = [scenarios[0]]
        int_scenarios = [scenarios[0]]
    else:
        int_candidates = [
            s for s in scenarios if any(k in s.casefold() for k in ("cli", "integration", "e2e", "full"))
        ]
        if int_candidates:
            int_scenarios = int_candidates
            fn_scenarios = [s for s in scenarios if s not in int_scenarios] or [scenarios[0]]
        else:
            fn_scenarios = scenarios[:-1]
            int_scenarios = [scenarios[-1]]

    bound_fn: list[FunctionCaseSpec] = []
    for idx, fn_case in enumerate(function_cases):
        sid = fn_scenarios[idx % len(fn_scenarios)]
        bound_fn.append(fn_case.model_copy(update={"scenario_id": sid}))

    bound_int: list[IntegrationCaseSpec] = []
    for idx, int_case in enumerate(integration_cases):
        sid = int_scenarios[idx % len(int_scenarios)]
        bound_int.append(int_case.model_copy(update={"scenario_id": sid}))

    # Ensure every declared scenario has at least one assigned case.
    assigned = {c.scenario_id for c in bound_fn} | {c.scenario_id for c in bound_int}
    for sid in scenarios:
        if sid not in assigned and bound_fn:
            extra = bound_fn[0].model_copy(update={"case_id": f"{bound_fn[0].case_id}-{sid}", "scenario_id": sid})
            bound_fn.append(extra)
            assigned.add(sid)

    obligation_to_cases: dict[str, list[str]] = {oid: [] for oid in obligation_ids}
    for fn_c in bound_fn:
        for oid in fn_c.obligation_ids:
            if oid in obligation_to_cases:
                obligation_to_cases[oid].append(fn_c.case_id)
    for int_c in bound_int:
        for oid in int_c.obligation_ids:
            if oid in obligation_to_cases:
                obligation_to_cases[oid].append(int_c.case_id)

    for oid in obligation_ids:
        if not obligation_to_cases[oid]:
            # Attach boundary/first native function case if no heuristic matched.
            native_fn = [c for c in bound_fn if c.expected_path == "native"]
            if native_fn:
                target = native_fn[0]
                target.obligation_ids.append(oid)
                obligation_to_cases[oid].append(target.case_id)
            else:
                diagnostics.append(f"No case assigned to obligation {oid}")

    return bound_fn, bound_int, obligation_to_cases, diagnostics


class TestGenerator:
    """Materialize and freeze deterministic dynamic test plans before execution."""

    def prepare_plan(
        self,
        workspace: Path,
        request: RequestEnvelope,
        prepare_input: DynamicPrepareInput,
        *,
        budget: BudgetConfig | None = None,
    ) -> tuple[ScenarioManifest, MaterializedPlan]:
        budget_cfg = budget or BudgetConfig()
        plan_id = f"{prepare_input.phase}-{request.requested_scope}"
        scenarios = ["function-differential", "obligation-boundaries", "integration-cli"]
        if not prepare_input.obligation_ids:
            scenarios = ["function-differential", "integration-cli"]
        manifest = ScenarioManifest(plan_id=plan_id, scenarios=scenarios)
        materialized = self.materialize_for_plan(
            workspace=workspace,
            request=request,
            source_manifest=prepare_input.source_manifest,
            semantic_contract=prepare_input.semantic_contract,
            obligation_ids=prepare_input.obligation_ids,
            phase=prepare_input.phase,
            test_plan=manifest,
            budget=budget_cfg,
        )
        return manifest, materialized

    def materialize_from_run(
        self,
        workspace: Path,
        request: RequestEnvelope,
        run_input: DynamicInput,
        *,
        budget: BudgetConfig | None = None,
    ) -> MaterializedPlan:
        return self.materialize_for_plan(
            workspace=workspace,
            request=request,
            source_manifest=run_input.source_manifest,
            semantic_contract=run_input.semantic_contract,
            obligation_ids=run_input.obligation_ids,
            phase=run_input.phase,
            test_plan=run_input.test_plan,
            budget=budget,
        )

    def materialize_for_plan(
        self,
        *,
        workspace: Path,
        request: RequestEnvelope,
        source_manifest: SourceSnapshot,
        semantic_contract: SemanticContract,
        obligation_ids: list[str],
        phase: str,
        test_plan: ScenarioManifest,
        budget: BudgetConfig | None = None,
    ) -> MaterializedPlan:
        budget_cfg = budget or BudgetConfig()
        test_plan_sha256 = compute_request_sha256(test_plan.model_dump(mode="json"))
        seed = _seed_from_request(
            phase,
            request.job_id,
            request.requested_scope,
            request.source_manifest_sha256,
            request.semantic_contract_sha256,
            test_plan.plan_id,
        )
        module_path, entrypoint, function_name = _discover_python_targets(
            workspace, source_manifest, request.requested_scope
        )
        fn_cases, fn_diag, unsupported = _build_function_cases(
            contract=semantic_contract,
            module_path=module_path,
            function_name=function_name,
            phase=phase,
            seed=seed,
            obligation_ids=obligation_ids,
            budget=budget_cfg,
        )
        int_cases = _build_integration_cases(
            workspace=workspace,
            contract=semantic_contract,
            entrypoint=entrypoint,
            target_module_path=module_path,
            target_function=function_name,
            phase=phase,
            seed=seed,
            obligation_ids=obligation_ids,
        )
        bound_fn, bound_int, obligation_map, bind_diag = _bind_scenarios(
            test_plan.scenarios, fn_cases, int_cases, obligation_ids
        )
        final_budget = budget_cfg.model_copy(
            update={
                "required_function_cases": len(bound_fn),
                "required_integration_cases": len(bound_int),
            }
        )
        return MaterializedPlan(
            plan_id=test_plan.plan_id,
            test_plan_sha256=test_plan_sha256,
            phase=phase,  # type: ignore[arg-type]
            generator_name=GENERATOR_NAME,
            generator_version=hypothesis.__version__,
            seed=seed,
            source_manifest_sha256=request.source_manifest_sha256,
            semantic_contract_sha256=request.semantic_contract_sha256,
            obligation_ids=list(obligation_ids),
            required_scenarios=list(test_plan.scenarios),
            function_cases=bound_fn,
            integration_cases=bound_int,
            obligation_to_cases=obligation_map,
            budget=final_budget,
            generation_diagnostics=[*fn_diag, *bind_diag],
            unsupported_reasons=unsupported,
        )


def save_materialized_plan(workspace: Path, plan: MaterializedPlan) -> JsonValue:
    """Persist a frozen MaterializedPlan artifact inside the workspace and return FileDigest dict."""
    rel = f".fasteranything/dynamic/plans/{plan.test_plan_sha256}.json"
    target = resolve_workspace_path(workspace, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = canonical_bytes(plan.model_dump(mode="json"))
    target.write_bytes(data)
    return {
        "path": rel,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def load_materialized_plan(workspace: Path, test_plan_sha256: str) -> MaterializedPlan | None:
    """Load a previously prepared MaterializedPlan if present and matching its SHA-256."""
    rel = f".fasteranything/dynamic/plans/{test_plan_sha256}.json"
    target = resolve_workspace_path(workspace, rel)
    if not target.is_file():
        return None
    loaded = MaterializedPlan.model_validate(load_strict_json(target.read_bytes()))
    if loaded.test_plan_sha256 != test_plan_sha256:
        raise ValueError("stored materialized plan digest mismatch")
    return loaded
