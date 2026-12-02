"""Local test helpers for dynamic verification tests."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from fasteranything.contracts.canonical import compute_request_sha256


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def file_digest(workspace: Path, rel: str) -> dict[str, str]:
    return {"path": rel, "sha256": sha256_file(workspace / rel)}


def build_semantic_contract(
    *,
    contract_id: str = "floor-half",
    input_domain: dict[str, Any] | None = None,
    observable_behavior: list[str] | None = None,
    integer_range: tuple[int | None, int | None] = (-100, 100),
    float_abs_tol: float = 0.0,
    float_rel_tol: float = 0.0,
    nonfinite_policy: str = "Nonfinite numbers are outside the integer input domain.",
    bool_int_policy: str = "Exclude booleans from the integer input domain.",
    bytes_str_policy: str = "Both bytes and strings are outside the input domain.",
    exception_policy: str = "Compare exception types when the baseline raises.",
    mutation_policy: str = "Leave the input list unchanged.",
    alias_policy: str = "Preserve the caller's list and return an integer.",
) -> dict[str, Any]:
    return {
        "contract_id": contract_id,
        "input_domain": input_domain if input_domain is not None else {"xs": "list[int]", "max_length": 4096},
        "observable_behavior": observable_behavior or ["return_sum_of_floors"],
        "integer_range": list(integer_range),
        "intermediate_overflow": "Use Python integer arithmetic without truncation.",
        "float_abs_tol": float_abs_tol,
        "float_rel_tol": float_rel_tol,
        "nonfinite_policy": nonfinite_policy,
        "bool_int_policy": bool_int_policy,
        "bytes_str_policy": bytes_str_policy,
        "exception_policy": exception_policy,
        "mutation_policy": mutation_policy,
        "alias_policy": alias_policy,
    }


def make_candidate_artifact(
    workspace: Path,
    *,
    candidate_id: str,
    wrapper_rel: str,
    build_rel: str,
    binary_rel: str,
    extra_files: list[str] | None = None,
) -> dict[str, Any]:
    rels = [wrapper_rel, build_rel, binary_rel, *(extra_files or [])]
    digests = [file_digest(workspace, r) for r in dict.fromkeys(rels)]
    return {
        "candidate_id": candidate_id,
        "candidate_manifest": {"files": digests},
        "wrapper": file_digest(workspace, wrapper_rel),
        "build": file_digest(workspace, build_rel),
        "binary": file_digest(workspace, binary_rel),
    }


def make_dynamic_request(
    workspace: Path,
    *,
    request_id: str = "dyn-req",
    job_id: str = "job-1",
    optimization_mode: str = "HYBRID_FUNCTION",
    requested_scope: str = "sum_half_floor",
    source_files: list[str],
    semantic_contract: dict[str, Any],
    artifact: dict[str, Any],
    obligation_ids: list[str],
    phase: str = "public_repair",
    operation: str = "run",
    test_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    source_manifest = {"files": [file_digest(workspace, p) for p in source_files]}
    payload: dict[str, Any] = {
        "source_manifest": source_manifest,
        "semantic_contract": semantic_contract,
        "artifact": artifact,
        "obligation_ids": obligation_ids,
        "phase": phase,
        "operation": operation,
    }
    test_plan_sha: str | None = None
    if operation == "run":
        plan = test_plan or {
            "plan_id": f"{phase}-{requested_scope}",
            "scenarios": ["function-differential", "integration-cli"],
        }
        payload["test_plan"] = plan
        test_plan_sha = compute_request_sha256(plan)

    req: dict[str, Any] = {
        "protocol_version": "0.1.0",
        "request_id": request_id,
        "job_id": job_id,
        "optimization_mode": optimization_mode,
        "requested_scope": requested_scope,
        "candidate_id": artifact["candidate_id"],
        "comparison_targets": None,
        "target_set_sha256": None,
        "source_manifest_sha256": compute_request_sha256(source_manifest),
        "semantic_contract_sha256": compute_request_sha256(semantic_contract),
        "test_plan_sha256": test_plan_sha,
        "benchmark_plan_sha256": None,
        "payload": payload,
    }
    req["request_sha256"] = compute_request_sha256(req)
    return req


def write_build_meta(
    path: Path,
    *,
    candidate_id: str,
    wrapper_path: Path,
    binary_path: Path,
    source_manifest_sha256: str,
    entrypoint: str,
) -> None:
    meta = {
        "candidate_id": candidate_id,
        "wrapper_sha256": sha256_file(wrapper_path),
        "binary_sha256": sha256_file(binary_path),
        "source_manifest_sha256": source_manifest_sha256,
        "entrypoint": entrypoint,
        "abi": "c-abi-x64",
    }
    path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def compile_c_dll(c_source: str, out_dll: Path) -> bool:
    """Compile a C shared library (.dll on Windows) using gcc if available."""
    gcc = shutil.which("gcc")
    if not gcc:
        return False
    src = out_dll.with_suffix(".c")
    src.write_text(c_source, encoding="utf-8")
    out_dll.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [gcc, "-shared", "-O2", "-static-libgcc", str(src), "-o", str(out_dll)],
        check=True,
        capture_output=True,
    )
    return out_dll.is_file()
