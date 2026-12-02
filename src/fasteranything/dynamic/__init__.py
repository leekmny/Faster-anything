"""Dynamic differential verification, counterexample shrinking, and confirmation engine."""

from .cli import main, run_cli_files
from .comparator import Comparator
from .engine import DynamicCancelledOrTimeout, DynamicEngine, evaluate_dynamic, prepare_dynamic, run_dynamic
from .generator import TestGenerator, load_materialized_plan, save_materialized_plan
from .models import (
    COMPARATOR_VERSION,
    DYNAMIC_MODULE_VERSION,
    GENERATOR_NAME,
    BudgetConfig,
    CaseOutcome,
    CaseStatus,
    ChildShrinkRecord,
    DynamicEvidenceReport,
    ExpectedPath,
    FileChange,
    FunctionCaseSpec,
    IntegrationCaseSpec,
    IntegrationNormalization,
    MaterializedPlan,
    ObligationEvidence,
    ObservedCall,
    ObservedProcess,
)
from .observation import ObservationAdapter, verify_artifact_binding
from .shrinker import CounterexampleShrinker

__all__ = [
    "COMPARATOR_VERSION",
    "DYNAMIC_MODULE_VERSION",
    "GENERATOR_NAME",
    "BudgetConfig",
    "CaseOutcome",
    "CaseStatus",
    "ChildShrinkRecord",
    "Comparator",
    "CounterexampleShrinker",
    "DynamicCancelledOrTimeout",
    "DynamicEngine",
    "DynamicEvidenceReport",
    "ExpectedPath",
    "FileChange",
    "FunctionCaseSpec",
    "IntegrationCaseSpec",
    "IntegrationNormalization",
    "MaterializedPlan",
    "ObligationEvidence",
    "ObservationAdapter",
    "ObservedCall",
    "ObservedProcess",
    "TestGenerator",
    "evaluate_dynamic",
    "load_materialized_plan",
    "main",
    "prepare_dynamic",
    "run_cli_files",
    "run_dynamic",
    "save_materialized_plan",
    "verify_artifact_binding",
]
