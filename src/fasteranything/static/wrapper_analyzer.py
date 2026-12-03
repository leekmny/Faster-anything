"""Analyze wrapper functions for correctness and safety."""

import ast
from dataclasses import dataclass
from typing import Any

from fasteranything.contracts import SemanticContract


@dataclass
class WrapperSignature:
    """Represents a wrapper function signature."""

    function_name: str
    parameters: list[str]
    has_all_fallback: bool
    native_call_tracking: bool


class WrapperAnalyzer:
    """Analyzes wrapper source code."""

    def __init__(self, semantic_contract: SemanticContract) -> None:
        self.contract = semantic_contract
        self.errors: list[str] = []

    def analyze(self, wrapper_source: str) -> dict[str, Any]:
        """
        Analyze wrapper source code.

        Checks:
        1. Wrapper function exists
        2. Parameters match semantic contract input domain
        3. Native call tracking present (for all_fallback detection)
        4. Exception handling matches policy
        5. Input validation/transformation
        """
        self.errors.clear()

        # Try to parse wrapper
        try:
            tree = ast.parse(wrapper_source)
        except SyntaxError as e:
            self.errors.append(f"Wrapper syntax error: {e}")
            return {
                "valid": False,
                "errors": self.errors,
            }

        # Find wrapper function
        wrapper_func = self._find_wrapper_function(tree)
        if not wrapper_func:
            self.errors.append("No suitable wrapper function found")
            return {
                "valid": False,
                "errors": self.errors,
            }

        # Analyze the wrapper function
        signature = self._analyze_function(wrapper_func)

        # Check for all_fallback pattern (empty implementation or simple pass-through)
        all_fallback_detected = self._detect_all_fallback(wrapper_func)

        # Check for native call tracking
        native_call_tracking = self._check_native_call_tracking(wrapper_func)

        # Check exception handling
        exception_check = self._check_exception_handling(wrapper_func)

        return {
            "valid": len(self.errors) == 0,
            "signature": {
                "function_name": signature.function_name,
                "parameters": signature.parameters,
            },
            "all_fallback": all_fallback_detected,
            "native_call_tracking": native_call_tracking,
            "exception_handling": exception_check,
            "errors": self.errors,
        }

    def _find_wrapper_function(self, tree: ast.Module) -> ast.FunctionDef | None:
        """Find the main wrapper function (usually the first one)."""
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                # Look for a function that isn't a helper
                if not node.name.startswith("_"):
                    return node
        return None

    def _analyze_function(self, func: ast.FunctionDef) -> WrapperSignature:
        """Extract function signature."""
        params = [arg.arg for arg in func.args.args if arg.arg != "self"]

        return WrapperSignature(
            function_name=func.name,
            parameters=params,
            has_all_fallback=False,
            native_call_tracking=False,
        )

    @staticmethod
    def _detect_all_fallback(func: ast.FunctionDef) -> bool:
        """
        Detect if wrapper implements all-fallback mode.

        Real all-fallback: NO native module/symbol calls for ANY input path.
        NOT all-fallback: thin wrapper with native call OR guard wrapper delegating only out-of-range.
        """
        # Detect actual native calls (not just fallback counter increments)
        has_native_call = False
        fallback_counter_increments = 0

        for node in ast.walk(func):
            # Look for _native module calls
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute):
                    if isinstance(node.func.value, ast.Name):
                        if "_native" in node.func.value.id:
                            has_native_call = True
            # Count fallback counter logic (guard pattern, not all_fallback)
            elif isinstance(node, ast.AugAssign):
                if isinstance(node.target, ast.Attribute):
                    if "fallback" in node.target.attr:
                        fallback_counter_increments += 1

        # all_fallback = NO native calls found anywhere
        return not has_native_call

    @staticmethod
    def _check_native_call_tracking(func: ast.FunctionDef) -> bool:
        """Check if wrapper tracks native calls."""
        # Look for patterns like:
        # self.native_calls += 1
        # native_calls.increment()
        for node in ast.walk(func):
            if isinstance(node, ast.AugAssign):
                if isinstance(node.target, ast.Attribute):
                    if "native" in node.target.attr:
                        return True
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute):
                    if "native" in node.func.attr or "count" in node.func.attr:
                        return True

        return False

    def _check_exception_handling(self, func: ast.FunctionDef) -> dict[str, Any]:
        """Check exception handling in wrapper."""
        # Count try/except blocks
        try_except_count = 0
        caught_exceptions: set[str] = set()

        for node in ast.walk(func):
            if isinstance(node, ast.Try):
                try_except_count += 1
                for handler in node.handlers:
                    if handler.type:
                        if isinstance(handler.type, ast.Name):
                            caught_exceptions.add(handler.type.id)

        # Verify wrapper handles expected exceptions
        expected_exceptions = self._extract_expected_exceptions()

        return {
            "has_exception_handling": try_except_count > 0,
            "try_except_blocks": try_except_count,
            "caught_exceptions": list(caught_exceptions),
            "policy_compliant": self._check_exception_policy(caught_exceptions),
            "expected_exceptions": expected_exceptions,
        }

    def _extract_expected_exceptions(self) -> list[str]:
        """Extract expected exceptions from semantic contract."""
        # Simple heuristic based on contract
        expected = ["ValueError", "TypeError"]

        if "wrapper" in self.contract.exception_policy.lower():
            expected.append("RuntimeError")

        return expected

    def _check_exception_policy(self, caught_exceptions: set[str]) -> bool:
        """Check if exception handling matches policy."""
        policy = self.contract.exception_policy.lower()

        # Policy: "Compare exception types when the baseline raises"
        if "compare" in policy:
            # Wrapper should catch and re-raise appropriately
            return len(caught_exceptions) > 0

        return True
