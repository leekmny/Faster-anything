"""Internal typed models for dynamic differential testing, observation, and shrinking."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictFloat, StrictInt

from fasteranything.contracts.models import FileDigest, Identifier, SHA256

DYNAMIC_MODULE_VERSION = "0.1.0"
COMPARATOR_VERSION = "0.1.0"
GENERATOR_NAME = "fasteranything.dynamic.hypothesis_generator"

CaseKind = Literal["function", "integration"]
ExpectedPath = Literal["native", "fallback_or_guard", "any"]
CaseStatus = Literal[
    "MATCH",
    "MISMATCH",
    "NATIVE_PATH_VIOLATION",
    "CANDIDATE_CRASH",
    "TIME_LIMIT",
    "OUTPUT_LIMIT",
    "REFERENCE_UNAVAILABLE",
    "CANCELLED",
    "UNCONFIRMED_PATH",
    "UNSUPPORTED_CASE",
    "NOT_RUN",
]


class DynamicModel(BaseModel):
    """Strict internal model forbidding unknown fields and non-finite JSON numbers."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class BudgetConfig(DynamicModel):
    """Separation of generation budget from required scenario/case denominator."""

    function_budget: StrictInt = Field(default=24, ge=1)
    integration_budget: StrictInt = Field(default=4, ge=1)
    required_function_cases: StrictInt = Field(default=0, ge=0)
    required_integration_cases: StrictInt = Field(default=0, ge=0)
    case_timeout_ms: StrictInt = Field(default=5_000, gt=0)
    batch_timeout_ms: StrictInt = Field(default=20_000, gt=0)
    shrink_budget: StrictInt = Field(default=25, ge=0)


class FunctionCaseSpec(DynamicModel):
    """A single materialized function-level differential test case."""

    case_id: Identifier
    scenario_id: Identifier
    source: Literal["manual", "boundary", "hypothesis", "guard", "confirmation_variant"]
    expected_path: ExpectedPath
    obligation_ids: list[Identifier] = Field(default_factory=list)
    module_path: str
    function: Identifier
    args: list[JsonValue] = Field(default_factory=list)
    kwargs: dict[str, JsonValue] = Field(default_factory=dict)
    arg_alias_groups: list[list[StrictInt]] = Field(default_factory=list)
    input_sha256: SHA256


class IntegrationNormalization(DynamicModel):
    """Explicitly frozen normalization rules for full-workload output comparison."""

    normalize_temp_paths: StrictBool = False
    normalize_json: StrictBool = False
    normalize_csv_newlines: StrictBool = False
    ignore_stderr: StrictBool = False


class IntegrationCaseSpec(DynamicModel):
    """A single materialized full-workload CLI regression case."""

    case_id: Identifier
    scenario_id: Identifier
    source: Literal["manual", "workspace_input", "generated_cli", "confirmation_variant"]
    expected_path: ExpectedPath
    obligation_ids: list[Identifier] = Field(default_factory=list)
    entrypoint: str
    target_module_path: str
    target_function: Identifier
    argv: list[str]
    stdin_b64: str = ""
    cwd: str = "."
    env: dict[str, str] = Field(default_factory=dict)
    staged_files: dict[str, str] = Field(default_factory=dict)
    normalization: IntegrationNormalization = Field(default_factory=IntegrationNormalization)
    expected_nonzero_exit: StrictBool = False
    input_sha256: SHA256


class MaterializedPlan(DynamicModel):
    """Frozen test plan with concrete inputs, seeds, and obligation mappings."""

    plan_id: Identifier
    test_plan_sha256: SHA256
    phase: Literal["public_repair", "final_confirmation"]
    generator_name: Identifier
    generator_version: Identifier
    seed: StrictInt
    source_manifest_sha256: SHA256
    semantic_contract_sha256: SHA256
    obligation_ids: list[Identifier]
    required_scenarios: list[Identifier]
    function_cases: list[FunctionCaseSpec]
    integration_cases: list[IntegrationCaseSpec]
    obligation_to_cases: dict[str, list[Identifier]]
    budget: BudgetConfig
    generation_diagnostics: list[str] = Field(default_factory=list)
    unsupported_reasons: list[str] = Field(default_factory=list)


class ObservedCall(DynamicModel):
    """Observed execution of a single function invocation inside an isolated worker."""

    status: Literal["RETURNED", "RAISED", "INTERRUPTED", "NOT_RUN", "ERROR", "TIMEOUT", "CANCELLED"]
    value: JsonValue = None
    exception_type: str | None = None
    post_args: list[JsonValue] | None = None
    post_kwargs: dict[str, JsonValue] | None = None
    mutated: StrictBool = False
    return_aliases_input: StrictBool = False
    arg_aliases_preserved: StrictBool = True
    native_calls: StrictInt | None = Field(default=None, ge=0)
    fallback_calls: StrictInt | None = Field(default=None, ge=0)
    loaded_binaries: list[FileDigest] = Field(default_factory=list)
    symbol_entries: list[str] = Field(default_factory=list)
    elapsed_ns: StrictInt | None = Field(default=None, ge=0)
    diagnostic: str | None = None


class FileChange(DynamicModel):
    """Observed file addition, modification, or deletion during a process run."""

    path: str
    kind: Literal["created", "modified", "deleted"]
    before_sha256: SHA256 | None = None
    after_sha256: SHA256 | None = None
    content_b64: str | None = None


class ObservedProcess(DynamicModel):
    """Observed execution of a full Python workload process."""

    status: Literal["COMPLETED", "TIMEOUT", "CANCELLED", "ERROR", "NOT_RUN"]
    returncode: StrictInt | None = None
    stdout_b64: str = ""
    stderr_b64: str = ""
    stdout_truncated: StrictBool = False
    stderr_truncated: StrictBool = False
    file_changes: list[FileChange] = Field(default_factory=list)
    native_calls: StrictInt | None = Field(default=None, ge=0)
    fallback_calls: StrictInt | None = Field(default=None, ge=0)
    loaded_binaries: list[FileDigest] = Field(default_factory=list)
    symbol_entries: list[str] = Field(default_factory=list)
    elapsed_ms: StrictFloat = Field(default=0.0, ge=0)
    diagnostic: str | None = None


class CaseOutcome(DynamicModel):
    """Comparison outcome for a single materialized case."""

    case_id: Identifier
    scenario_id: Identifier
    kind: CaseKind
    expected_path: ExpectedPath
    status: CaseStatus
    reason: str
    obligation_ids: list[Identifier] = Field(default_factory=list)
    native_verified: StrictBool = False
    baseline_summary: dict[str, JsonValue] = Field(default_factory=dict)
    candidate_summary: dict[str, JsonValue] = Field(default_factory=dict)


class ChildShrinkRecord(DynamicModel):
    """Minimized counterexample produced in a separate child plan."""

    child_plan_id: Identifier
    child_plan_sha256: SHA256
    parent_request_id: Identifier
    parent_plan_sha256: SHA256
    parent_case_id: Identifier
    kind: CaseKind
    attempts: StrictInt = Field(ge=0)
    minimized_input: dict[str, JsonValue]
    repro_command: list[str]
    diff: dict[str, JsonValue]
    deterministic: StrictBool = True
    flaky_notes: str | None = None


class ObligationEvidence(DynamicModel):
    """Detailed traceability linking a static obligation_id to dynamic cases."""

    obligation_id: Identifier
    assigned_case_ids: list[Identifier]
    executed: StrictBool
    passed: StrictBool
    scope: str
    reason: str


class DynamicEvidenceReport(DynamicModel):
    """Complete auditable evidence bundle stored as an artifact."""

    module_version: Identifier
    comparator_version: Identifier
    request_id: Identifier
    job_id: Identifier
    candidate_id: Identifier
    phase: Literal["public_repair", "final_confirmation"]
    test_plan_sha256: SHA256
    restricted: StrictBool
    seed: StrictInt
    case_outcomes: list[CaseOutcome]
    obligation_evidence: list[ObligationEvidence]
    shrink_records: list[ChildShrinkRecord]
    diagnostics: list[str]
