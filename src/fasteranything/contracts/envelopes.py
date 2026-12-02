"""The module boundary validates an untrusted reply against the original signed request."""

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, Self, TypeVar

from pydantic import BaseModel, Field, JsonValue, StrictBool, ValidationError, model_validator

from .canonical import IntegrityError, compute_request_sha256, load_strict_json, resolve_file
from .models import (
    SHA256, BenchmarkPlan, BenchmarkResult, BenchmarkStatus, BuildResult, CandidateArtifact, CheckStatus,
    ComparisonTarget, Contract, DynamicComparisonResult, FileDigest, Identifier, OptimizationMode,
    ScenarioManifest, SemanticContract, SimilarityEvidence, SourceSnapshot, StaticAnalysisResult,
)


class Context(Contract):
    protocol_version: Literal["0.1.0"]
    request_id: Identifier
    job_id: Identifier
    optimization_mode: OptimizationMode
    requested_scope: Identifier
    candidate_id: Identifier | None
    comparison_targets: list[ComparisonTarget] | None
    target_set_sha256: SHA256 | None
    source_manifest_sha256: SHA256
    semantic_contract_sha256: SHA256
    test_plan_sha256: SHA256 | None
    benchmark_plan_sha256: SHA256 | None
    request_sha256: SHA256


class RequestEnvelope(Context):
    payload: dict[str, JsonValue]


class CacheInfo(Contract):
    reused: StrictBool
    original_evidence: list[FileDigest]
    original_run_at: datetime | None

    @model_validator(mode="after")
    def require_origin(self) -> Self:
        if self.reused and (not self.original_evidence or self.original_run_at is None):
            raise ValueError("cache reuse requires dated original evidence")
        return self


class ResponseEnvelope(Context):
    module_id: Literal["static", "dynamic", "benchmarks"]
    module_version: Identifier
    status: CheckStatus | BenchmarkStatus
    diagnostics: list[str]
    artifacts: list[FileDigest]
    elapsed_ms: Annotated[float, Field(ge=0, strict=True)]
    fixture: StrictBool
    cache_info: CacheInfo
    payload: dict[str, JsonValue]

    @property
    def is_live_success(self) -> bool:
        return not self.fixture and self.status in {CheckStatus.PASS, BenchmarkStatus.COMPLETED}


class SourceInput(Contract):
    source_manifest: SourceSnapshot
    semantic_contract: SemanticContract
    experiment: FileDigest | None = None


class StaticInput(SourceInput):
    artifact: CandidateArtifact


class _DynamicContext(StaticInput):
    obligation_ids: list[Identifier]
    phase: Literal["public_repair", "final_confirmation"]


class DynamicPrepareInput(_DynamicContext):
    operation: Literal["prepare"]


class DynamicInput(_DynamicContext):
    operation: Literal["run"] = "run"
    test_plan: ScenarioManifest
    plan_evidence: list[FileDigest] = Field(default_factory=list)


class PreparedTestPlan(Contract):
    operation: Literal["prepare"]
    test_plan: ScenarioManifest
    test_plan_sha256: SHA256


class BenchmarkContext(SourceInput):
    phase: Literal["selection", "final_confirmation"] | None = None
    target_contracts: dict[Identifier, SemanticContract] | None = None


class PrepareInput(BenchmarkContext):
    operation: Literal["prepare"]


class RunInput(BenchmarkContext):
    operation: Literal["run"]
    plan: BenchmarkPlan
    plan_evidence: list[FileDigest] = Field(default_factory=list)


class PreparedPlan(Contract):
    operation: Literal["prepare"]
    plan: BenchmarkPlan
    benchmark_plan_sha256: SHA256


Model = TypeVar("Model", bound=BaseModel)


def _parse(model_type: type[Model], value: object) -> Model:
    try:
        return model_type.model_validate(value)
    except ValidationError as exc:
        for error in exc.errors(include_input=False):
            cause = error.get("ctx", {}).get("error")
            if isinstance(cause, IntegrityError):
                raise cause from exc
        raise


def _digest(model: BaseModel) -> str:
    return compute_request_sha256(model.model_dump(mode="json"))


def _match(matches: bool, reason: str) -> None:
    if not matches:
        raise IntegrityError(reason)


def validate_request(module_id: str, data: object) -> RequestEnvelope:
    if isinstance(data, RequestEnvelope):
        data = data.model_dump(mode="json")
    req = _parse(RequestEnvelope, data)
    _match(req.request_sha256 == compute_request_sha256(data), "request digest mismatch")

    src: SourceInput
    if module_id in {"static", "dynamic"}:
        if req.candidate_id is None or req.comparison_targets is not None or req.target_set_sha256 is not None:
            raise ValueError("single-candidate envelope required")
        if req.benchmark_plan_sha256 is not None:
            raise ValueError("benchmark plan on correctness request")
        if module_id == "dynamic":
            dyn: _DynamicContext
            if req.payload.get("operation") == "prepare":
                dyn = _parse(DynamicPrepareInput, req.payload)
                if req.test_plan_sha256 is not None:
                    raise ValueError("dynamic prepare requires a null test plan")
            else:
                fixed = _parse(DynamicInput, req.payload)
                _match(req.test_plan_sha256 == _digest(fixed.test_plan), "test plan mismatch")
                dyn = fixed
            if len(dyn.obligation_ids) != len(set(dyn.obligation_ids)):
                raise ValueError("duplicate delegated obligation")
            single: StaticInput = dyn
        else:
            if req.test_plan_sha256 is not None:
                raise ValueError("static requires a null test plan")
            single = _parse(StaticInput, req.payload)
        _match(single.artifact.candidate_id == req.candidate_id, "candidate identity mismatch")
        src = single
    elif module_id == "benchmarks":
        targets = req.comparison_targets
        if req.candidate_id is not None or targets is None or len(targets) < 2:
            raise ValueError("expected baseline and correctness-checked candidates")
        if req.test_plan_sha256 is not None:
            raise ValueError("benchmarks requires a null test plan")
        ids = [t.target_id for t in targets]
        if ids != sorted(set(ids)) or sum(t.role == "baseline" for t in targets) != 1:
            raise ValueError("expected unique sorted target IDs and one baseline")
        _match(compute_request_sha256([t.model_dump(mode="json") for t in targets]) == req.target_set_sha256,
               "target set changed")
        baseline = next(t for t in targets if t.role == "baseline")
        _match(_digest(baseline.snapshot) == req.source_manifest_sha256, "baseline snapshot mismatch")
        if req.payload.get("operation") == "run":
            run = _parse(RunInput, req.payload)
            if run.phase is not None and run.plan.workload_roles is None:
                raise ValueError("phased comparison requires fixed full workload roles")
            _match(req.benchmark_plan_sha256 == _digest(run.plan), "stored benchmark plan changed")
            _match(run.plan.target_set_sha256 == req.target_set_sha256, "plan bound to another target set")
            src = run
        else:
            src = _parse(PrepareInput, req.payload)
            if req.benchmark_plan_sha256 is not None:
                raise ValueError("prepare requires a null benchmark plan")
        if isinstance(src, BenchmarkContext) and src.phase is not None:
            candidates = {t.target_id for t in targets if t.role == "candidate"}
            _match(src.target_contracts is not None and set(src.target_contracts) == candidates,
                   "candidate contracts do not match benchmark targets")
            if src.phase == "final_confirmation" and len(candidates) != 1:
                raise ValueError("confirmation requires exactly one frozen candidate")
    else:
        raise ValueError("unknown module")
    _match(req.source_manifest_sha256 == _digest(src.source_manifest), "source snapshot mismatch")
    _match(req.semantic_contract_sha256 == _digest(src.semantic_contract), "semantic contract mismatch")
    return req


def _check_dynamic(req: RequestEnvelope, reply: ResponseEnvelope) -> None:
    dyn = _parse(DynamicInput, req.payload)
    result = _parse(DynamicComparisonResult, reply.payload)
    _match(_digest(dyn.artifact) == result.artifact_sha256, "dynamic artifact mismatch")
    _match(dyn.phase == result.phase, "dynamic phase mismatch")
    ids = [o.obligation_id for o in result.obligations]
    if len(set(ids)) != len(ids) or not set(ids).issubset(dyn.obligation_ids):
        raise ValueError("duplicate or unknown obligation result")
    passed = set(result.passed_scenario_ids)
    required = set(dyn.test_plan.scenarios)
    if len(passed) != len(result.passed_scenario_ids) or not passed.issubset(required):
        raise ValueError("duplicate or unknown passing scenario")
    if reply.status == CheckStatus.PASS:
        if passed != required:
            raise ValueError("PASS lacks results for required scenarios")
        if (
            set(ids) != set(dyn.obligation_ids)
            or not all(o.executed and o.passed for o in result.obligations)
            or not result.function_cases_passed or not result.integration_cases_passed
            or result.counterexamples
        ):
            raise ValueError("PASS lacks complete passing dynamic evidence")


def _check_dynamic_prepare(reply: ResponseEnvelope) -> None:
    if reply.status in {CheckStatus.PASS, CheckStatus.FAIL}:
        raise ValueError("dynamic prepare cannot issue a behavior verdict")
    if reply.status == CheckStatus.INDETERMINATE:
        prepared = _parse(PreparedTestPlan, reply.payload)
        _match(_digest(prepared.test_plan) == prepared.test_plan_sha256, "returned test plan changed")
    elif reply.payload not in ({}, {"operation": "prepare"}):
        raise ValueError("unsuccessful dynamic prepare cannot supply observations or a plan")


def _check_benchmark(req: RequestEnvelope, reply: ResponseEnvelope) -> None:
    completed = reply.status == BenchmarkStatus.COMPLETED
    operation = req.payload["operation"]
    payload = reply.payload
    if not completed:
        if payload.get("operation", operation) != operation:
            raise ValueError("benchmark response operation changed")
        if operation == "prepare" and (
            {"samples", "ranking", "rankings", "rank", "ranks", "metrics", "ranking_uncertain"}
            & payload.keys()
        ):
            raise ValueError("benchmark prepare cannot return measurements or rankings")
        if "metrics" in payload:
            raise ValueError("incomplete benchmarks cannot supply decision statistics")
        result_fields = (("plan", "benchmark_plan_sha256") if operation == "prepare"
                         else ("samples", "environment_fingerprint"))
        partial = {key: payload[key] for key in result_fields if key in payload}
        if not partial:
            return
        payload = {"operation": operation, **partial}
    if operation == "prepare":
        prepared = _parse(PreparedPlan, payload)
        _match(_digest(prepared.plan) == prepared.benchmark_plan_sha256, "returned plan digest mismatch")
        _match(prepared.plan.target_set_sha256 == req.target_set_sha256, "returned plan target mismatch")
        if req.payload.get("phase") is not None and prepared.plan.workload_roles is None:
            raise ValueError("phased comparison requires fixed full workload roles")
        return
    run = _parse(RunInput, req.payload)
    result = _parse(BenchmarkResult, payload)
    targets = {t.target_id: _digest(t) for t in req.comparison_targets or []}
    # Exactly one paired measurement per scheduled target/workload/block.
    seen: set[tuple[str, str, str]] = set()
    workloads, blocks = set(run.plan.workload_ids), set(run.plan.block_ids)
    for sample in result.samples:
        if run.phase is not None:
            _match(result.environment_fingerprint is not None
                   and sample.environment_fingerprint == result.environment_fingerprint,
                   "sample does not belong to the evaluation PC")
        _match(targets.get(sample.target_id) == sample.target_sha256, "sample target mismatch")
        _match(sample.benchmark_plan_sha256 == req.benchmark_plan_sha256, "sample plan mismatch")
        _match(sample.unit == run.plan.unit and sample.workload_id in workloads
               and sample.block_id in blocks, "sample outside scheduled plan")
        key = (sample.target_id, sample.workload_id, sample.block_id)
        _match(key not in seen, "duplicate scheduled sample")
        seen.add(key)
    if completed:
        _match(len(seen) == len(targets) * len(workloads) * len(blocks), "missing scheduled sample")
        if run.phase is not None or result.metrics:
            _match(set(result.metrics) == set(targets), "missing or extra target statistics")
            if result.environment_fingerprint is None or result.ranking_uncertain is None:
                raise ValueError("missing benchmark environment or ranking uncertainty")
            for target in req.comparison_targets or []:
                metric = result.metrics[target.target_id]
                if (metric.function_median_ns is not None or metric.function_ci95 is not None) and (
                    run.plan.workload_roles is not None and "function" not in run.plan.workload_roles.values()
                ):
                    raise ValueError("function statistics need scheduled function measurements")
                if (run.phase == "final_confirmation" and target.role == "candidate"
                        and metric.sufficient_samples and metric.workload_ci95 is None):
                    raise ValueError("confirmation needs a full workload speedup interval")


def validate_response(module_id: str, request: RequestEnvelope, data: object) -> ResponseEnvelope:
    req = validate_request(module_id, request)
    if isinstance(data, ResponseEnvelope):
        data = data.model_dump(mode="json")
    reply = _parse(ResponseEnvelope, data)
    if reply.cache_info.reused and (
        module_id == "benchmarks" or req.payload.get("operation") == "prepare"
        or req.payload.get("phase") == "final_confirmation"
    ):
        raise IntegrityError("a fresh module execution is required")
    _match(reply.module_id == module_id, "wrong responding module")
    for field in Context.model_fields:
        _match(getattr(reply, field) == getattr(req, field), f"response context mismatch: {field}")
    if module_id == "benchmarks":
        BenchmarkStatus(reply.status)
        _check_benchmark(req, reply)
    else:
        CheckStatus(reply.status)
        if module_id == "dynamic" and req.payload.get("operation") == "prepare":
            _check_dynamic_prepare(reply)
        elif reply.status in {CheckStatus.PASS, CheckStatus.FAIL} or (
            module_id == "static" and reply.status == CheckStatus.INDETERMINATE
            and "artifact_sha256" in reply.payload
        ):
            if module_id == "dynamic":
                _check_dynamic(req, reply)
            else:
                result = _parse(StaticAnalysisResult, reply.payload)
                artifact = _parse(StaticInput, req.payload).artifact
                _match(_digest(artifact) == result.artifact_sha256, "static artifact mismatch")
                if result.similarity_evidence is not None:
                    _match(result.similarity_evidence in reply.artifacts, "similarity evidence not published")
                    if reply.status == CheckStatus.FAIL and not result.blocking_diagnostics:
                        raise ValueError("structural similarity alone cannot fail a candidate")
                ids = [o.obligation_id for o in result.obligations]
                if len(set(ids)) != len(ids):
                    raise ValueError("duplicate delegated obligation")
                if reply.status == CheckStatus.PASS and (
                    not result.required_checks_complete or result.blocking_diagnostics
                ):
                    raise ValueError("PASS lacks complete unblocked static evidence")
    return reply


def verify_files(workspace: Path, files: list[FileDigest]) -> None:
    for file in files:
        path = resolve_file(workspace, file.path)
        try:
            with path.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError as exc:
            raise IntegrityError("artifact unreadable") from exc
        _match(actual == file.sha256, "workspace file digest mismatch")


def verify_response_files(workspace: Path, request: RequestEnvelope, reply: ResponseEnvelope) -> None:
    verify_files(workspace, [*reply.artifacts, *reply.cache_info.original_evidence])
    if reply.module_id == "static" and reply.payload.get("similarity_evidence") is not None:
        result = _parse(StaticAnalysisResult, reply.payload)
        assert result.similarity_evidence is not None
        raw = resolve_file(workspace, result.similarity_evidence.path).read_bytes()
        measured = _parse(SimilarityEvidence, load_strict_json(raw))
        _match(measured.artifact_sha256 == result.artifact_sha256
               and measured.source_manifest_sha256 == request.source_manifest_sha256
               and measured.structural_similarity == result.structural_similarity,
               "similarity receipt differs from the claim or its bound inputs")


def _artifact_files(artifact: CandidateArtifact) -> list[FileDigest]:
    files = [*artifact.candidate_manifest.files, artifact.wrapper, artifact.build, artifact.binary]
    if artifact.provenance is not None:
        p = artifact.provenance
        files.extend((p.source, p.generated_source, p.lockfile))
    return files


def request_files(request: RequestEnvelope) -> list[FileDigest]:
    files = _parse(SourceSnapshot, request.payload["source_manifest"]).files.copy()
    if request.payload.get("experiment") is not None:
        files.append(_parse(FileDigest, request.payload["experiment"]))
    evidence = request.payload.get("plan_evidence", [])
    if isinstance(evidence, list):
        files.extend(_parse(FileDigest, item) for item in evidence)
    if request.candidate_id is not None:
        files.extend(_artifact_files(_parse(CandidateArtifact, request.payload["artifact"])))
    for target in request.comparison_targets or []:
        files.extend(target.snapshot.files)
        if target.artifact is not None:
            files.extend(_artifact_files(target.artifact))
    return files


def verify_request_files(workspace: Path, request: RequestEnvelope) -> None:
    files = request_files(request)
    verify_files(workspace, list({(f.path, f.sha256): f for f in files}.values()))
    source = SourceSnapshot.model_validate(request.payload["source_manifest"])
    artifacts = [t.artifact for t in request.comparison_targets or [] if t.artifact is not None]
    if request.candidate_id is not None:
        artifacts.append(CandidateArtifact.model_validate(request.payload["artifact"]))
    contracts = request.payload.get("target_contracts")
    for artifact in artifacts:
        p = artifact.provenance
        if p is None:  # Stage 1 artifacts had no embedded build receipt.
            continue
        expected = request.semantic_contract_sha256
        if isinstance(contracts, dict):
            expected = compute_request_sha256(contracts[artifact.candidate_id])
        _match(p.semantic_contract_sha256 == expected and p.source in source.files,
               "candidate build does not match source or semantic contract")
        raw = resolve_file(workspace, artifact.build.path).read_bytes()
        receipt = _parse(BuildResult, load_strict_json(raw))
        _match(receipt.candidate_id == artifact.candidate_id and receipt.provenance == p
               and receipt.status == "BUILT" and receipt.exit_code == 0
               and [*receipt.artifacts, artifact.build] == artifact.candidate_manifest.files
               and all(f in receipt.artifacts for f in (
                   artifact.wrapper, artifact.binary, p.generated_source, p.lockfile
               )), "build receipt does not bind the candidate files")
