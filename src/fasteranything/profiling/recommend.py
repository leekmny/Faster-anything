"""Stage 2 workload policy. Python is the baseline and Rust is the enabled backend."""

from collections.abc import Mapping
from typing import Any

from fasteranything.backends.signature import RustSignature
from fasteranything.contracts import LanguageRecommendationReport
from .sources import Selection


class LanguageRecommender:
    version = "hybrid-2.1"

    def recommend(
        self,
        job_id: str,
        selections: list[Selection],
        profile: dict[str, Any],
        capabilities: Mapping[str, str],
        overrides: dict[str, str],
    ) -> LanguageRecommendationReport:
        recommendations: dict[str, list[str]] = {}
        rationale: dict[str, str] = {}
        excluded: dict[str, dict[str, str]] = {}
        unverified: dict[str, list[str]] = {}
        rows = {row["target"]: row for row in profile["functions"]}
        for selection in selections:
            target = selection.target
            row = rows.get(target, {})
            calls = row.get("calls", 0)
            own = row.get("self_seconds", 0)
            wall = profile["entry_wall_ns"]
            share = own * 1e9 / wall if wall else 0
            shapes = row.get("argument_shapes", {})
            has_lists = any(shape.get("type") == "list" for shape in shapes.values())
            max_length = max((s.get("max_length", 0) for s in shapes.values()), default=0)
            reasons = {
                name: "No Stage 2 backend implementation."
                for name in ("go", "cpp", "zig", "nim", "mojo", "julia")
            }
            uncertainty = ["Guard, conversion and FFI costs need native end-to-end measurement."]
            if not selection.supported:
                reasons["rust"] = "; ".join(selection.reasons)
            elif not profile["execution"]["evidence_complete"]:
                reasons["rust"] = "Profile did not complete."
            elif not calls:
                reasons["rust"] = "No call to the target in the representative workload."
            elif capabilities.get("Rust tools (Windows)") != "READY":
                reasons["rust"] = "Rust build tools are blocked or unverified by doctor."
            else:
                try:
                    RustSignature.from_source(
                        selection.source, selection.qualname, selection.semantic_contract
                    )
                except ValueError as exc:
                    reasons["rust"] = str(exc)
            order = ["python"]
            if "rust" not in reasons:
                # List elements need individual Python conversions; short, frequent calls
                # seldom amortize the crossing. Actual benchmark decisions belong to core.
                minimum_per_call = 0.00002
                if has_lists:
                    minimum_per_call = 0.0003 if max_length >= 256 else 0.0001
                dense = share >= 0.10 and own / calls >= minimum_per_call
                order = ["rust", "python"] if dense else ["python", "rust"]
            if profile["amdahl"]["reason"]:
                uncertainty.append(profile["amdahl"]["reason"])
            requested = overrides.get(target)
            if requested:
                if requested in order:
                    order.remove(requested)
                    order.insert(0, requested)
                else:
                    uncertainty.append(f"Requested {requested} is unavailable for this target.")
            recommendations[target] = order
            excluded[target] = reasons
            unverified[target] = uncertainty
            rationale[target] = (
                f"{calls} calls; {share:.1%} of entrypoint wall time in Python self time; "
                f"observed argument types {', '.join(s['type'] for s in shapes.values()) or 'unknown'}; "
                f"maximum observed sequence length {max_length}; "
                + (
                    "per-element list conversion."
                    if has_lists
                    else "buffer/scalar conversion policy."
                )
            )
        return LanguageRecommendationReport(
            job_id=job_id,
            policy_version=self.version,
            recommendations=recommendations,
            rationale=rationale,
            excluded=excluded,
            unverified=unverified,
            overrides=overrides,
        )
