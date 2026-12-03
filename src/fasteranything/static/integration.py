"""Integration analyzer - orchestrates full static analysis pipeline."""

import ast
import hashlib
import re
from pathlib import Path

from fasteranything.contracts import CheckStatus, StaticAnalysisResult, compute_request_sha256
from fasteranything.contracts.envelopes import StaticInput
from fasteranything.contracts.models import Obligation, OptimizationMode

from .analysis import PythonSemanticAnalyzer
from .analyzer import StaticAnalysisEngine
from .artifact_validator import ArtifactValidator
from .wrapper_analyzer import WrapperAnalyzer


def artifact_digest(static_input: StaticInput) -> str:
    """Digest that binds the result to the exact candidate artifact (protocol 0.1.0)."""
    return compute_request_sha256(static_input.artifact.model_dump(mode="json"))


class StaticAnalysisPipeline:
    """Orchestrates the complete static analysis pipeline.

    Result semantics (matches fixtures/contracts/static.response.json):
    - blocking_diagnostics: definite static failures -> status FAIL
    - obligations: conditions handed to dynamic checks; they do NOT make the
      required static checks incomplete -> status PASS
    """

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.resolve()
        self.diagnostics: list[str] = []
        self.obligations: list[Obligation] = []
        self.notes: list[str] = []
        self.indeterminate_reasons: list[str] = []
        self.unsupported_reasons: list[str] = []
        self.engine = StaticAnalysisEngine()

    def run(self, static_input: StaticInput, optimization_mode: OptimizationMode | None = None) -> StaticAnalysisResult:
        self.diagnostics.clear()
        self.obligations.clear()
        self.notes.clear()
        self.indeterminate_reasons.clear()
        self.unsupported_reasons.clear()

        digest = artifact_digest(static_input)
        candidate = static_input.artifact
        contract = static_input.semantic_contract

        # Default to HYBRID_FUNCTION if not provided
        if optimization_mode is None:
            optimization_mode = OptimizationMode.HYBRID_FUNCTION

        # Check optimization_mode support
        if optimization_mode == OptimizationMode.WHOLE_PROJECT:
            self.unsupported_reasons.append("WHOLE_PROJECT mode not yet implemented; only HYBRID_FUNCTION supported")
            return self._result(digest, complete=False, status=CheckStatus.UNSUPPORTED)

        # Step 1: artifact integrity (paths, existence, SHA256)
        validator = ArtifactValidator(self.workspace)
        if not validator.validate(candidate, []):
            self.diagnostics.extend(validator.get_errors())
            return self._result(digest, complete=False, status=CheckStatus.FAIL)

        # Step 2: baseline Python semantics
        baseline = next(
            (fd for fd in static_input.source_manifest.files if fd.path.endswith(".py")), None
        )
        if baseline is None:
            self.diagnostics.append("No Python source found in source manifest")
            return self._result(digest, complete=False, status=CheckStatus.FAIL)
        try:
            source_code = (self.workspace / baseline.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            self.diagnostics.append(f"Failed to read source: {exc}")
            return self._result(digest, complete=False, status=CheckStatus.FAIL)

        analyzer = PythonSemanticAnalyzer(contract)
        source_analysis = analyzer.analyze_source(source_code)
        if source_analysis.get("has_error"):
            self.diagnostics.append(str(source_analysis.get("error", "Unknown error")))
            return self._result(digest, complete=False, status=CheckStatus.FAIL)
        self.diagnostics.extend(analyzer.diagnostics)

        # Step 3: wrapper (only when it is Python source; the wire format does not require it)
        wrapper_code = (self.workspace / candidate.wrapper.path).read_text(
            encoding="utf-8", errors="replace"
        )
        try:
            ast.parse(wrapper_code)
        except SyntaxError:
            self.notes.append("wrapper is not Python source; wrapper checks skipped")
        else:
            wrapper = WrapperAnalyzer(contract).analyze(wrapper_code)
            if not wrapper.get("valid"):
                self.diagnostics.extend(wrapper.get("errors", []))
            elif wrapper.get("all_fallback"):
                self.diagnostics.append("Wrapper implements all-fallback; no native optimization occurs")

        # Step 4: candidate source analysis (Rust, Go, C++)
        self._analyze_candidate_sources(candidate, contract)

        # Step 5: delegated obligations, de-duplicated by ID
        seen: set[str] = set()
        for obligation in analyzer.obligations:
            if obligation.obligation_id not in seen:
                seen.add(obligation.obligation_id)
                self.obligations.append(obligation)

        return self._result(digest, complete=not (self.diagnostics or self.unsupported_reasons),
                          status=self.get_status())

    def _analyze_candidate_sources(self, candidate, contract) -> list[str]:
        """Analyze candidate source files (Rust, Go, C++) for semantic issues."""
        for file_digest in candidate.candidate_manifest.files:
            path = file_digest.path
            language = None

            if path.endswith(".rs"):
                language = "rust"
            elif path.endswith(".go"):
                language = "go"
            elif path.endswith((".cpp", ".cc", ".cxx")):
                language = "cpp"
            elif path.endswith((".h", ".hpp")):
                continue
            else:
                continue

            try:
                source = (self.workspace / path).read_text(encoding="utf-8")
                self._verify_hash(source, file_digest.sha256, path)
            except (OSError, UnicodeDecodeError) as exc:
                self.diagnostics.append(f"Failed to read candidate source {path}: {exc}")
                return []
            except ValueError as exc:
                self.diagnostics.append(f"Hash mismatch for {path}: {exc}")
                return []

            # Simple pattern matching for critical semantic issues
            lines = source.split("\n")
            for line_num, line in enumerate(lines, 1):
                # Detect truncating division (/) when floor division (//) is needed
                if contract.integer_range[0] is not None and contract.integer_range[0] < 0:
                    # Check for simple division without correction
                    if re.search(r'\s/\s(?![=/])', line):
                        if language == "rust" and "div_euclid" not in line and "checked_div" not in line:
                            self.diagnostics.append(
                                f"Floor division semantic error in {path}:{line_num}: "
                                f"Division `/` truncates toward zero; Python `//` floors toward -inf"
                            )
                        elif language in ("go", "cpp"):
                            self.diagnostics.append(
                                f"Floor division semantic error in {path}:{line_num}: "
                                f"Division `/` truncates toward zero; Python `//` floors toward -inf"
                            )

                    # Check for modulo (%) when signed behavior matters
                    if "%" in line and "%%" not in line:
                        self.diagnostics.append(
                            f"Signed modulo semantic issue in {path}:{line_num}: "
                            f"Modulo `%` behavior differs from Python with negative operands"
                        )

        return []

    def _verify_hash(self, content: str, expected_sha256: str, path: str) -> None:
        """Verify file hash matches manifest."""
        actual_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if actual_sha256 != expected_sha256:
            raise ValueError(
                f"Hash mismatch for {path}: expected {expected_sha256}, got {actual_sha256}"
            )

    def _result(self, digest: str, *, complete: bool,
                status: CheckStatus | None = None) -> StaticAnalysisResult:
        if status is None:
            status = self.get_status()

        return StaticAnalysisResult(
            artifact_sha256=digest,
            required_checks_complete=complete and status != CheckStatus.UNSUPPORTED,
            blocking_diagnostics=list(self.diagnostics),
            obligations=list(self.obligations),
        )

    def get_status(self) -> CheckStatus:
        """Determine overall status based on findings."""
        if self.diagnostics:
            return CheckStatus.FAIL
        if self.unsupported_reasons:
            return CheckStatus.UNSUPPORTED
        if self.indeterminate_reasons:
            return CheckStatus.INDETERMINATE
        return CheckStatus.PASS
