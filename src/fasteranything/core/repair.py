"""A serializable, bounded schedule; reserve a model call durably before dispatch."""

from collections import Counter
from collections.abc import Sequence
from hashlib import sha256
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from fasteranything.contracts import canonical_bytes, compute_request_sha256
from fasteranything.storage._files import clean

type Failure = Literal["compile_error", "static_violation", "dynamic_mismatch", "candidate_crash",
                       "candidate_timeout", "performance_no_gain", "provider_error",
                       "infrastructure_error"]


def public_counterexample(cases: Sequence[dict], parameters: Sequence[str]) -> list[dict]:
    """Release one bounded public input and its observations from the public repair phase."""
    allowed = {"args", "kwargs", "input", "expected", "actual", "exception", "obligation_id", *parameters}
    examples = []
    for case in cases:
        if case.get("visibility", "public") != "public" or case.get("minimized") is False:
            continue
        example = clean({k: v for k, v in case.items() if k in allowed})
        if example and len(canonical_bytes(example)) <= 2048:
            examples.append(example)
    return sorted(examples, key=lambda v: len(canonical_bytes(v)))[:1]


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    initial_per_language: int = Field(default=2, ge=1)
    max_repairs: int = Field(default=3, ge=0)
    max_model_calls: int = Field(default=24, ge=1)
    wall_seconds: float = Field(default=1800, gt=0)
    token_limit: int | None = Field(default=None, gt=0)
    threshold: float = Field(default=1.10, gt=0)


class RepairQueue:
    def __init__(self, policy: Policy, data: dict[str, Any]):
        self.policy, self.data = policy, data

    @classmethod
    def new(cls, pairs: Sequence[tuple[str, str]], policy: Policy) -> "RepairQueue":
        # Rotate languages first. The quota of initial proposals is per language across targets.
        targets: dict[str, list[str]] = {}
        for target, language in dict.fromkeys(pairs):
            targets.setdefault(language, []).append(target)
        if len(targets) > policy.max_model_calls:
            raise ValueError("model call budget cannot cover each enabled language")
        pending = []
        coverage: Counter[str] = Counter()
        eligible = Counter(target for choices in targets.values() for target in choices)
        for index in range(policy.initial_per_language):
            for language, choices in targets.items():
                target = min(choices, key=lambda t: (coverage[t], eligible[t]))
                coverage[target] += 1
                pending.append({"target": target, "language": language, "initial": index + 1,
                                "repair": 0, "feedback": {}})
        return cls(policy, {"pending": pending, "calls": 0, "sources": [], "errors": {}})

    def reserve(self) -> dict[str, Any] | None:
        if not self.data["pending"]:
            return None
        if self.data["pending"][0].get("saved_body"):
            return self.data["pending"].pop(0)
        if self.data["calls"] >= self.policy.max_model_calls:
            return None
        attempt = self.data["pending"].pop(0)
        self.data["calls"] += 1
        return {**attempt, "number": self.data["calls"]}

    def register_source(self, attempt: dict[str, Any], body: str) -> bool:
        key = [attempt["target"], attempt["language"], sha256(body.encode()).hexdigest()]
        if key in self.data["sources"]:
            return False
        self.data["sources"].append(key)
        return True

    def failure(self, attempt: dict[str, Any], kind: Failure, public: dict[str, Any]) -> str:
        language, target = attempt["language"], attempt["target"]
        if kind in {"provider_error", "infrastructure_error"}:
            self.data["pending"] = [p for p in self.data["pending"] if p["language"] != language]
            return kind
        key = compute_request_sha256([language, target, attempt["initial"]])
        signature = compute_request_sha256([kind, public])
        errors = self.data["errors"].setdefault(key, [])
        if signature in errors:
            return "repeated_error"
        errors.append(signature)
        if attempt["repair"] >= self.policy.max_repairs:
            return "repair_limit"
        if self.data["calls"] >= self.policy.max_model_calls:
            return "model_call_limit"
        retry = {k: attempt[k] for k in ("target", "language", "initial", "previous_source") if k in attempt}
        self.data["pending"].append({**retry, "repair": attempt["repair"] + 1,
                                     "feedback": {"kind": kind, **public}})
        return "scheduled"
