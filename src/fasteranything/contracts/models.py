from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictFloat, StrictInt,
    SerializerFunctionWrapHandler, model_serializer, model_validator,
)

from .canonical import check_relative

Identifier = Annotated[str, Field(min_length=1)]
SHA256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
RelativePath = Annotated[str, AfterValidator(check_relative)]
Count = Annotated[StrictInt, Field(ge=0)]
Positive = Annotated[StrictInt, Field(gt=0)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class OptimizationMode(StrEnum):
    HYBRID_FUNCTION = "HYBRID_FUNCTION"
    WHOLE_PROJECT = "WHOLE_PROJECT"


class CheckStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INDETERMINATE = "INDETERMINATE"
    UNSUPPORTED = "UNSUPPORTED"
    ERROR = "ERROR"


class BenchmarkStatus(StrEnum):
    COMPLETED = "COMPLETED"
    INCONCLUSIVE = "INCONCLUSIVE"
    UNSUPPORTED = "UNSUPPORTED"
    ERROR = "ERROR"
    CANCELLED = "CANCELLED"


class Outcome(StrEnum):
    IMPROVED = "IMPROVED"
    BASELINE_RETAINED = "BASELINE_RETAINED"
    NO_VALID_CANDIDATE = "NO_VALID_CANDIDATE"
    INCONCLUSIVE = "INCONCLUSIVE"
    BLOCKED = "BLOCKED"
    ERROR = "ERROR"
    CANCELLED = "CANCELLED"
    INTERRUPTED = "INTERRUPTED"


class Coverage(StrEnum):
    FULL = "FULL"
    PARTIAL = "PARTIAL"
    UNSUPPORTED = "UNSUPPORTED"


class Capability(StrEnum):
    READY = "READY"
    FIXTURE_ONLY = "FIXTURE_ONLY"
    NOT_CONFIGURED = "NOT_CONFIGURED"
    BLOCKED = "BLOCKED"


class FileDigest(Contract):
    path: RelativePath
    sha256: SHA256


class SourceSnapshot(Contract):
    files: Annotated[list[FileDigest], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_paths(self) -> Self:
        paths = [entry.path.casefold() for entry in self.files]
        if len(set(paths)) != len(paths):
            raise ValueError("duplicate snapshot file")
        return self


class ProjectManifest(Contract):
    project_id: Identifier
    entrypoint: RelativePath
    snapshot: SourceSnapshot
    project_path: str = "."
    interpreter: str | None = None
    argv: list[str] = Field(default_factory=list)
    absolute_argv_indices: list[Count] = Field(default_factory=list)
    cwd: str = "."
    environment_keys: list[str] = Field(default_factory=list)
    representative_inputs: list[FileDigest] = Field(default_factory=list)
    modules: dict[RelativePath, str] = Field(default_factory=dict)
    imports: dict[RelativePath, list[str]] = Field(default_factory=dict)
    calls: dict[str, list[str]] = Field(default_factory=dict)
    external_packages: list[str] = Field(default_factory=list)
    resources: list[FileDigest] = Field(default_factory=list)
    selected_targets: list[str] = Field(default_factory=list)
    retained_python: list[str] = Field(default_factory=list)

    def staged_snapshot(self, prefix: str) -> SourceSnapshot:
        entries = sorted([*self.snapshot.files, *self.resources], key=lambda f: f.path)
        return SourceSnapshot(files=[FileDigest(path=f"{prefix}/{f.path}", sha256=f.sha256)
                                     for f in entries])


class SemanticContract(Contract):
    contract_id: Identifier
    input_domain: dict[str, JsonValue]
    observable_behavior: Annotated[list[Identifier], Field(min_length=1)]
    integer_range: tuple[StrictInt | None, StrictInt | None]
    intermediate_overflow: Identifier
    float_abs_tol: Annotated[StrictInt | StrictFloat, Field(ge=0)]
    float_rel_tol: Annotated[StrictInt | StrictFloat, Field(ge=0)]
    nonfinite_policy: Identifier
    bool_int_policy: Identifier
    bytes_str_policy: Identifier
    exception_policy: Identifier
    mutation_policy: Identifier
    alias_policy: Identifier

    @model_validator(mode="after")
    def ordered_integer_range(self) -> Self:
        lower, upper = self.integer_range
        if lower is not None and upper is not None and lower > upper:
            raise ValueError("reversed integer bounds")
        return self


class ScenarioManifest(Contract):
    plan_id: Identifier
    scenarios: Annotated[list[Identifier], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_scenarios(self) -> Self:
        if len(set(self.scenarios)) != len(self.scenarios):
            raise ValueError("duplicate scenario ID")
        return self


class OptimizationJob(Contract):
    job_id: Identifier
    project: ProjectManifest
    optimization_mode: OptimizationMode
    requested_scope: Identifier


class LanguageRecommendationReport(Contract):
    job_id: Identifier
    recommendations: dict[Identifier, list[Identifier]]
    rationale: dict[Identifier, str]
    policy_version: str | None = None
    excluded: dict[str, dict[str, str]] = Field(default_factory=dict)
    unverified: dict[str, list[str]] = Field(default_factory=dict)
    overrides: dict[str, str] = Field(default_factory=dict)


class CoverageResult(Contract):
    coverage: Coverage
    covered: list[Identifier]
    missing: list[Identifier]


class BuildProvenance(Contract):
    source: FileDigest
    target: Identifier
    target_language: Literal["Rust", "Go", "C++"]
    model: Identifier
    prompt_version: Identifier
    fixture: StrictBool
    module_name: Identifier
    generated_source: FileDigest
    template_sha256: SHA256
    lockfile: FileDigest
    semantic_contract_sha256: SHA256
    toolchain: dict[str, str]
    build_options: list[str]


class CandidateArtifact(Contract):
    candidate_id: Identifier
    candidate_manifest: SourceSnapshot
    wrapper: FileDigest
    build: FileDigest
    binary: FileDigest
    provenance: BuildProvenance | None = None

    @model_serializer(mode="wrap")
    def _wire(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        # Stage 1 signed the exact wire object, including the absence of this field.
        if "provenance" not in self.model_fields_set:
            data.pop("provenance", None)
        return data


class BuildResult(Contract):
    candidate_id: Identifier
    exit_code: StrictInt
    artifacts: list[FileDigest]
    diagnostics: list[str]
    status: Literal["BUILT", "FAILED", "BLOCKED", "CANCELLED"] | None = None
    provenance: BuildProvenance | None = None


class Obligation(Contract):
    obligation_id: Identifier
    description: Identifier


Similarity = Annotated[StrictFloat, Field(ge=0, le=1)]


class SimilarityEvidence(Contract):
    artifact_sha256: SHA256
    source_manifest_sha256: SHA256
    method: Identifier
    structural_similarity: Similarity


class StaticAnalysisResult(Contract):
    artifact_sha256: SHA256
    required_checks_complete: StrictBool
    blocking_diagnostics: list[str]
    obligations: list[Obligation]
    structural_similarity: Similarity | None = None
    similarity_evidence: FileDigest | None = None

    @model_validator(mode="after")
    def require_similarity_evidence(self) -> Self:
        if (self.structural_similarity is None) != (self.similarity_evidence is None):
            raise ValueError("a structural similarity claim needs measured evidence")
        return self


class ObligationResult(Contract):
    obligation_id: Identifier
    executed: StrictBool
    passed: StrictBool


class DynamicComparisonResult(Contract):
    artifact_sha256: SHA256
    phase: Literal["public_repair", "final_confirmation"]
    obligations: list[ObligationResult]
    function_cases_passed: Count
    integration_cases_passed: Count
    passed_scenario_ids: list[Identifier] = Field(default_factory=list)
    counterexamples: list[dict[str, JsonValue]]


class ComparisonTarget(Contract):
    target_id: Identifier
    role: Literal["baseline", "candidate"]
    correctness_passed: StrictBool
    snapshot: SourceSnapshot
    artifact: CandidateArtifact | None

    @model_validator(mode="after")
    def candidate_binding(self) -> Self:
        if self.role == "baseline":
            if self.artifact is not None:
                raise ValueError("baseline cannot bind a candidate")
        elif (
            self.artifact is None or self.artifact.candidate_id != self.target_id
            or self.snapshot != self.artifact.candidate_manifest or not self.correctness_passed
        ):
            raise ValueError("candidate must bind a correctness-checked artifact")
        return self


class BenchmarkPlan(Contract):
    plan_id: Identifier
    target_set_sha256: SHA256
    workload_ids: Annotated[list[Identifier], Field(min_length=1)]
    block_ids: Annotated[list[Identifier], Field(min_length=1)]
    unit: Literal["ns"]
    workload_roles: dict[Identifier, Literal["full_workload", "function"]] | None = None
    workload_weights: dict[Identifier, Annotated[StrictFloat, Field(gt=0)]] | None = None

    @model_serializer(mode="wrap")
    def _wire(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        for field in ("workload_roles", "workload_weights"):
            if field not in self.model_fields_set:
                data.pop(field, None)
        return data

    @model_validator(mode="after")
    def unique_dimensions(self) -> Self:
        for values in (self.workload_ids, self.block_ids):
            if len(set(values)) != len(values):
                raise ValueError("duplicate plan dimension")
        if self.workload_roles is not None:
            full = {k for k, role in self.workload_roles.items() if role == "full_workload"}
            if set(self.workload_roles) != set(self.workload_ids) or not full:
                raise ValueError("plan must classify every workload and measure a full workload")
            if self.workload_weights is not None or len(full) > 1:
                if set(self.workload_weights or {}) != full:
                    raise ValueError("weights must cover every full workload")
        elif self.workload_weights is not None:
            raise ValueError("weights require workload roles")
        return self


class BenchmarkSample(Contract):
    target_id: Identifier
    target_sha256: SHA256
    benchmark_plan_sha256: SHA256
    workload_id: Identifier
    block_id: Identifier
    unit: Literal["ns"]
    elapsed: Positive
    environment_fingerprint: SHA256 | None = None


class TargetMetrics(Contract):
    """Statistics reported by the measurement module for one scheduled target."""

    workload_median_ns: Annotated[StrictFloat, Field(gt=0)]
    function_median_ns: Annotated[StrictFloat, Field(gt=0)] | None = None
    workload_ci95: tuple[StrictFloat, StrictFloat] | None = None
    function_ci95: tuple[StrictFloat, StrictFloat] | None = None
    sufficient_samples: StrictBool

    @model_validator(mode="after")
    def ordered_intervals(self) -> Self:
        for interval in (self.workload_ci95, self.function_ci95):
            if interval is not None and not (0 < interval[0] <= interval[1]):
                raise ValueError("invalid speedup interval")
        return self


class BenchmarkResult(Contract):
    operation: Literal["run"]
    samples: list[BenchmarkSample]
    environment_fingerprint: SHA256 | None = None
    metrics: dict[Identifier, TargetMetrics] = Field(default_factory=dict)
    ranking_uncertain: StrictBool | None = None


class ComparisonSummary(Contract):
    baseline_id: Identifier
    candidate_id: Identifier
    speedup: Annotated[float, Field(gt=0)]
    ci95_lower: Annotated[float, Field(gt=0)]
    ci95_upper: Annotated[float, Field(gt=0)]

    @model_validator(mode="after")
    def interval_order(self) -> Self:
        if self.ci95_lower > self.ci95_upper:
            raise ValueError("reversed confidence interval")
        return self


class OptimizationResult(Contract):
    job_id: Identifier
    outcome: Outcome
    selected_candidate_id: Identifier | None
    comparisons: list[ComparisonSummary]
    reasons: list[str]


class ReportModel(Contract):
    result: OptimizationResult
    evidence: list[FileDigest]
    fixture: StrictBool


class JobEvent(Contract):
    job_id: Identifier
    sequence: Count
    timestamp: datetime
    event_type: Identifier
    payload: dict[str, JsonValue]
