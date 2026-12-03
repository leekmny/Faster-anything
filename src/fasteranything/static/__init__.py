"""임채령 담당 다중 언어 정적 의미 분석 및 포팅 위험 검증 엔진."""

from .analyzer import StaticAnalysisEngine, ParserRegistry, ParserAdapter, AnalysisConfig
from .analysis import PythonSemanticAnalyzer
from .artifact_validator import ArtifactValidator
from .wrapper_analyzer import WrapperAnalyzer
from .integration import StaticAnalysisPipeline
from .utils import (
    utf8_offset_to_position, position_to_utf8_offset, Position,
    compute_evidence_id, calculate_coverage, CoverageDimension,
)

__all__ = [
    "StaticAnalysisEngine",
    "ParserRegistry",
    "ParserAdapter",
    "AnalysisConfig",
    "PythonSemanticAnalyzer",
    "ArtifactValidator",
    "WrapperAnalyzer",
    "StaticAnalysisPipeline",
    "utf8_offset_to_position",
    "position_to_utf8_offset",
    "Position",
    "compute_evidence_id",
    "calculate_coverage",
    "CoverageDimension",
]
