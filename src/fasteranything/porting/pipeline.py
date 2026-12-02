"""One Rust candidate from analysis to original-entrypoint smoke. No final verdict is issued."""

import hashlib
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fasteranything.ai import CandidateRequest, ModelProvider, ProviderError
from fasteranything.backends import BackendRegistry, RustBackend, RustSignature
from fasteranything.contracts import ExecutionResult, IntegrityError, ProjectManifest, SemanticContract
from fasteranything.contracts.canonical import canonical_bytes
from fasteranything.contracts.execution_models import WorkerBatchRequest, WorkerItem
from fasteranything.contracts.models import FileDigest
from fasteranything.doctor import inspect_tools
from fasteranything.execution.service import ExecutionService, LocalExecutionService
from fasteranything.profiling import analyze_project, verify_analysis
from fasteranything.profiling.project import ProfileSpec, command_for
from .workload import Workload


def _ok(result: ExecutionResult) -> bool:
    return (result.status == "COMPLETED" and result.returncode == 0
            and not result.stdout_truncated and not result.stderr_truncated)


def _file_changes(result: ExecutionResult) -> dict[str, str | None]:
    before, after = result.before_manifest or {}, result.after_manifest or {}
    return {path: after.get(path) for path in before.keys() | after.keys()
            if before.get(path) != after.get(path) and "__pycache__" not in Path(path).parts}


def _same_output(base: ExecutionResult, candidate: ExecutionResult) -> bool:
    return (_ok(base) and _ok(candidate) and base.stdout == candidate.stdout
            and base.stderr == candidate.stderr and _file_changes(base) == _file_changes(candidate))


def _compare_workers(execution: ExecutionService, workload: Workload, wrapper: Path,
                     items: list[WorkerItem]) -> dict[str, Any]:
    results = []
    for role in ("baseline", "candidate"):
        tree = workload.copy(f"worker-{role}", wrapper=wrapper if role == "candidate" else None)
        cwd = tree / workload.manifest.cwd
        source = tree / workload.source_file
        if not source.is_relative_to(cwd):
            cwd = tree
        batch = execution.run_worker_batch(WorkerBatchRequest(
            cwd=cwd.relative_to(workload.workspace).as_posix(), module_path=source.relative_to(cwd).as_posix(),
            function=workload.target, items=items, timeout_ms=workload.timeout_ms, env=workload.env,
        ))
        if batch.status != "COMPLETED":
            return {"matched": False, "cases": len(items), "status": batch.status, "role": role}
        results.append([item.model_dump(mode="json", exclude={"elapsed_ns"}) for item in batch.items])
    return {"matched": canonical_bytes(results[0]) == canonical_bytes(results[1]), "status": "COMPLETED",
            "cases": len(items), "baseline": results[0], "candidate": results[1]}


def run_rust_candidate(spec: dict[str, Any], *, workspace: Path, provider: ModelProvider,
                       worker_items: list[WorkerItem], model: str | None = None,
                       check_all_fallback: bool = False) -> dict[str, Any]:
    """Run one selected top-level function. The caller supplies a fresh output directory."""
    inputs = ProfileSpec.model_validate(spec)
    if len(inputs.targets) != 1 or not worker_items:
        raise ValueError("select exactly one target and supply one or more differential worker cases")
    project = inputs.project_path.resolve(strict=True)
    root = workspace.resolve()
    if root.is_relative_to(project):
        raise ValueError("choose an artifact directory outside the project")
    root.mkdir(parents=True, exist_ok=False)
    interpreter = command_for(inputs, project).interpreter
    execution = LocalExecutionService(root, worker_python=interpreter)
    backend = BackendRegistry(RustBackend(root, execution, python=interpreter)).get("Rust")
    capability = backend.capabilities()
    _, tools = inspect_tools(include_provider=False)
    analysis = analyze_project(spec, tool_capabilities=tools)
    report: dict[str, Any] = {
        "fixture": provider.fixture, "analysis_key": analysis["analysis_key"],
        "project_manifest": analysis["project_manifest"],
        "workload_sha256": analysis["profile"]["workload_sha256"],
        "language_recommendation_report": analysis["language_recommendation_report"],
        "source_manifest_sha256": analysis["source_manifest_sha256"], "outcome": None,
        "team_modules": dict.fromkeys(("static", "dynamic", "benchmarks"), "NOT_CONFIGURED"),
    }

    def finish(status: str, stage: str, *reasons: str) -> dict[str, Any]:
        verify_analysis(project, analysis)
        return {**report, "status": status, "stage": stage, "reasons": list(reasons)}

    observed = analysis["profile"]["execution"]
    if not observed["evidence_complete"]:
        status = observed["status"] if observed["status"] in {"TIMEOUT", "CANCELLED"} else "ERROR"
        return finish(status, "profile", "ORIGINAL_WORKLOAD_FAILED")
    if capability.status != "READY":
        return finish("BLOCKED", "toolchain", *capability.reasons)
    selection, = analysis["selections"]
    if not selection["supported"]:
        return finish("UNSUPPORTED", "analysis", *selection["reasons"])
    manifest = ProjectManifest.model_validate(analysis["project_manifest"])
    manifest.interpreter = interpreter
    contract = SemanticContract.model_validate(selection["semantic_contract"])
    report["semantic_contract"] = contract.model_dump(mode="json")
    target, filename = selection["qualname"], selection["file"]
    try:
        signature = RustSignature.from_source(selection["source"], target, contract)
    except ValueError as exc:
        return finish("UNSUPPORTED", "signature", str(exc))
    workload = Workload(project, root, manifest, filename, target, inputs.env,
                        inputs.stdin.encode(), inputs.timeout_ms)
    verify_analysis(project, analysis)
    source_tree = workload.copy("source")
    original = next(item for item in manifest.snapshot.files if item.path == filename)
    source = FileDigest(path=(source_tree / filename).relative_to(root).as_posix(), sha256=original.sha256)
    try:
        with execution.acquire_exclusive_benchmark_slot(inputs.job_id):
            candidate = provider.generate(CandidateRequest(
                target=target, python_source=selection["source"], rust_signature=signature.declaration,
                semantic_contract=contract.model_dump_json(),
            ), model=model)
    except ProviderError as exc:
        report.update(provider_status=exc.status, outcome=exc.outcome)
        return finish(exc.outcome, "provider", exc.reason)
    try:
        prepared = backend.prepare(signature=signature, rust_body=candidate.rust_body, source=source,
                                   semantic_contract=contract, model=candidate.model,
                                   prompt_version=candidate.prompt_version, fixture=candidate.fixture)
    except IntegrityError:
        raise
    except ValueError as exc:
        return finish("REJECTED", "generated_source", str(exc))
    try:
        build = backend.build(prepared)
    finally:
        backend.cleanup(prepared)
    report["build"] = build.model_dump(mode="json")
    if build.status != "BUILT":
        return finish(build.status or "ERROR", "build", *build.diagnostics)
    artifact = backend.describe_artifact(prepared)
    report["artifact"] = artifact.model_dump(mode="json")
    wrapper = root / backend.create_invocation(artifact)
    baseline = workload.run(execution, workload.copy("baseline"), capture_files=True)
    if not _ok(baseline):
        return finish("ERROR" if baseline.status == "COMPLETED" else baseline.status,
                      "baseline", "ORIGINAL_WORKLOAD_FAILED")
    checked_tree = workload.copy("precheck", wrapper=wrapper, record=True)
    checked = workload.run(execution, checked_tree, capture_files=True)
    evidence = workload.evidence(checked_tree, artifact.binary.sha256)
    report["precheck"] = asdict(evidence)
    if not _ok(checked):
        return finish("REJECTED" if checked.status == "COMPLETED" else checked.status,
                      "precheck", "CANDIDATE_WORKLOAD_FAILED")
    if evidence.reason:
        return finish("REJECTED", "precheck", evidence.reason)
    worker = _compare_workers(execution, workload, wrapper, worker_items)
    report["worker"] = worker
    if worker["status"] != "COMPLETED":
        return finish(worker["status"], "worker", f"{worker['role'].upper()}_WORKER_FAILED")
    if not _same_output(baseline, checked) or not worker["matched"]:
        return finish("REJECTED", "comparison", "BEHAVIOR_MISMATCH")
    if check_all_fallback:
        control = workload.copy("negative-control", wrapper=wrapper, record=True, all_fallback=True)
        result = workload.run(execution, control, capture_files=True)
        rejected = workload.evidence(control, artifact.binary.sha256)
        report["all_fallback"] = asdict(rejected)
        if (not _same_output(baseline, result) or rejected.reason != "NO_NATIVE_CALLS"
                or rejected.fallback_calls != evidence.target_calls):
            return finish("ERROR", "control", "ALL_FALLBACK_CONTROL_FAILED")

    # Validate immutable files before starting the clocks. Each CLI gets a fresh copy.
    wrapper = root / backend.create_invocation(artifact)
    original_run = workload.copy("timed-baseline")
    native_run = workload.copy("timed-candidate", wrapper=wrapper)
    with execution.acquire_exclusive_benchmark_slot(inputs.job_id):
        timed_base = workload.run(execution, original_run, capture_files=True)
        timed_candidate = workload.run(execution, native_run, capture_files=True)
    matched = _same_output(timed_base, timed_candidate) and _same_output(baseline, timed_base)
    report["timed"] = {"matched": matched, "baseline_process_ms": timed_base.elapsed_ms,
                       "candidate_process_ms": timed_candidate.elapsed_ms,
                       "stdout_sha256": hashlib.sha256(timed_candidate.stdout).hexdigest()}
    if not matched:
        return finish("REJECTED", "timed", "WORKLOAD_MISMATCH")
    return finish("COMPLETED", "timed")
