"""Run both repair policies on matched case specifications and report observed denominators."""

from collections import defaultdict
from collections.abc import Sequence
from copy import deepcopy
from time import monotonic
from typing import Any, Protocol

from fasteranything.contracts import compute_request_sha256
from fasteranything.core.repair import Policy
from fasteranything.core.service import Payload, ServiceReply


class _Records(Protocol):
    def records(self, job_id: str, kind: str) -> list[dict]: ...
    def events(self, job_id: str, after_sequence: int = 0) -> list[dict]: ...


class ExperimentService(Protocol):
    @property
    def store(self) -> _Records: ...
    def get_capabilities(self) -> ServiceReply: ...
    def create_job(self, spec: Payload) -> ServiceReply: ...
    def start_job(self, job_id: str) -> ServiceReply: ...
    def get_job(self, job_id: str) -> ServiceReply: ...


def _rate(success: int, total: int) -> dict[str, Any]:
    return {"numerator": success, "denominator": total, "rate": success / total if total else None}


def _call_usage(attempts: list[dict], events: list[dict], budgets: object) -> dict[str, Any]:
    calls: dict[int, int | None] = {}
    for row in attempts:
        if row.get("model_call", True) is False:
            continue
        number, tokens = row["number"], row.get("tokens_used")
        previous = calls.setdefault(number, None)
        if tokens is not None:
            if type(tokens) is not int or tokens < 0 or (previous is not None and previous != tokens):
                raise ValueError("invalid or conflicting token usage for a model call")
            calls[number] = tokens
    budget = budgets.get("model_calls", {}) if isinstance(budgets, dict) else {}
    uncertain = set(budget.get("unobserved", []))
    uncertain.update(e["payload"]["number"] for e in events if e["event_type"] == "unobserved_call")
    uncertain.difference_update(calls)
    reserved = budget.get("used")
    if reserved is not None:
        if type(reserved) is not int or reserved < len(calls) + len(uncertain):
            raise ValueError("recorded reservations conflict with model call evidence")
        missing = reserved - len(calls)
    else:
        missing = len(uncertain)
    tokens_seen = [n for n in calls.values() if n is not None]
    return {"observed_model_calls": len(calls), "reserved_model_calls": reserved,
            "unobserved_model_calls": missing, "observed_tokens": sum(tokens_seen) if tokens_seen else None,
            "calls_with_observed_tokens": len(tokens_seen)}


def _summarize(jobs: list[dict[str, Any]], rows: list[tuple[str, dict]]) -> dict[str, Any]:
    lineages: dict[tuple, list[dict]] = defaultdict(list)
    for job, row in rows:
        lineages[job, row["target"], row["language"], row["initial"]].append(row)
    first_valid = final_valid = 0
    errors: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for attempts in lineages.values():
        attempts.sort(key=lambda a: a["number"])
        if attempts[0]["repair"] != 0:
            raise ValueError("experiment lacks the initial attempt for a repaired candidate")
        succeeded = [i for i, a in enumerate(attempts) if a["valid"] is True]
        first_valid += int(any(attempts[i]["number"] == attempts[0]["number"] for i in succeeded))
        final_valid += int(bool(succeeded))
        first_error: dict[str, int] = {}
        for position, attempt in enumerate(attempts):
            if attempt.get("error_type"):
                first_error.setdefault(attempt["error_type"], position)
            if attempt.get("performance_no_gain"):
                first_error.setdefault("performance_no_gain", position)
        for kind, position in first_error.items():
            recovered = any(i > position for i in succeeded)
            if kind == "performance_no_gain":
                recovered = any(a.get("performance_recovered") for a in attempts[position + 1:])
            errors[kind][0] += int(recovered)
            errors[kind][1] += 1
    observed = sum(j["observed_model_calls"] for j in jobs)
    reserved = [j["reserved_model_calls"] for j in jobs]
    missing = sum(j["unobserved_model_calls"] for j in jobs)
    with_tokens = sum(j["calls_with_observed_tokens"] for j in jobs)
    return {"jobs": jobs, "fixture": any(j["fixture"] for j in jobs),
            "initial_valid_rate": _rate(first_valid, len(lineages)),
            "final_valid_rate": _rate(final_valid, len(lineages)),
            "recovery_by_error": {kind: _rate(*counts) for kind, counts in sorted(errors.items())},
            "model_calls": observed, "observed_model_calls": observed, "unobserved_model_calls": missing,
            "reserved_model_calls": sum(reserved) if None not in reserved else None,
            "elapsed_ms": sum(j["elapsed_ms"] for j in jobs),
            "observed_tokens": sum(j["observed_tokens"] or 0 for j in jobs) if with_tokens else None,
            "calls_with_observed_tokens": with_tokens,
            "token_usage_complete": bool(observed) and not missing and observed == with_tokens}


def _performance(service: ExperimentService, job_id: str, threshold: float,
                 events: list[dict]) -> tuple[set[str], set[str]]:
    failures = {e["payload"]["candidate_id"] for e in events
                if e["event_type"] == "performance_no_gain"}
    gains = set()
    for row in service.store.records(job_id, "benchmark"):
        if row["request"]["payload"].get("phase") != "selection" or row["response"]["status"] != "COMPLETED":
            continue
        for cid, metric in row["response"]["payload"].get("metrics", {}).items():
            interval = metric.get("workload_ci95")
            if metric["sufficient_samples"] and interval and interval[0] >= threshold:
                gains.add(cid)
    return failures, gains


def _conditions(service: ExperimentService) -> str:
    data = service.get_capabilities()["data"]
    return compute_request_sha256({k: data.get(k) for k in ("tools", "backends", "modules", "provider")})


def compare_repair(service: ExperimentService, cases: Sequence[Payload], *,
                   max_repairs: int | None = None) -> dict[str, Any]:
    """Run synchronous LocalApplicationService jobs without applying the generated candidates.

    A lineage is one case/target/language/initial proposal. For each error, count
    lineages with that error and those that later produced a valid candidate.
    Missing token observations stay missing. Wall time includes the entire job.
    """
    if not cases:
        raise ValueError("provide at least one case")
    conditions: str | None = None
    arms: dict[str, list[dict[str, Any]]] = {"one_shot": [], "finite_repair": []}
    rows: dict[str, list[tuple[str, dict]]] = {name: [] for name in arms}
    builds: dict[tuple[int, str], str] = {}
    snapshots: dict[int, str] = {}
    models: dict[tuple[int, str], str] = {}
    for case_number, base in enumerate(cases, start=1):
        policy = base.get("policy", {})
        if not isinstance(policy, dict):
            raise ValueError("case policy must be an object")
        options = Policy.model_validate(policy)
        allowance = options.max_repairs if max_repairs is None else max_repairs
        if type(allowance) is not int or allowance < 1:
            raise ValueError("provide a positive finite repair allowance")
        for name, limit in (("one_shot", 0), ("finite_repair", allowance)):
            current = _conditions(service)
            if conditions is not None and current != conditions:
                raise ValueError("available provider or toolchains changed between experiment jobs")
            conditions = current
            spec = deepcopy(base)
            spec.pop("job_id", None)
            comparable = {**spec, "policy": {k: v for k, v in policy.items() if k != "max_repairs"}}
            spec["policy"] = {**policy, "max_repairs": limit}
            started = monotonic()
            created = service.create_job(spec)
            job_id = created["data"].get("job_id")
            if not isinstance(job_id, str):
                raise ValueError("experiment job was not created")
            run = service.start_job(job_id)
            result = service.get_job(job_id)
            snapshot = result["data"]
            state = snapshot.get("state")
            if state not in ("COMPLETED", "ERROR", "BLOCKED", "CANCELLED", "INTERRUPTED"):
                raise ValueError("experiment requires a completed synchronous service run")
            elapsed_ms = (monotonic() - started) * 1000
            attempts = service.store.records(job_id, "attempt")
            sources = service.store.records(job_id, "source_snapshot")
            source_hash = compute_request_sha256(sources)
            if sources and snapshots.setdefault(case_number, source_hash) != source_hash:
                raise ValueError("case source snapshot changed between experiment jobs")
            events = service.store.events(job_id)
            usage = _call_usage(attempts, events, snapshot.get("budgets"))
            failures, gains = _performance(service, job_id, options.threshold, events)
            for row in attempts:
                row["performance_no_gain"] = row.get("candidate_id") in failures
                row["performance_recovered"] = row.get("candidate_id") in gains
                key = (case_number, row["language"])
                if row.get("model") and models.setdefault(key, row["model"]) != row["model"]:
                    raise ValueError("observed model changed between matched proposals")
            for build in service.store.records(job_id, "build"):
                p = build.get("provenance")
                if p:
                    identity = compute_request_sha256({k: p.get(k) for k in
                        ("model", "prompt_version", "toolchain", "template_sha256", "build_options", "fixture")})
                    key = (case_number, p["target_language"])
                    if builds.setdefault(key, identity) != identity:
                        raise ValueError("observed model, toolchain or build settings changed within matched cases")
            arms[name].append({"case": case_number, "case_sha256": compute_request_sha256(comparable),
                               "job_id": job_id, "state": state, "outcome": snapshot.get("outcome"),
                               "fixture": created["fixture"] or run["fixture"] or result["fixture"],
                               "elapsed_ms": elapsed_ms, "max_repairs": limit,
                               "source_snapshots_sha256": source_hash if sources else None, **usage})
            rows[name].extend((job_id, row) for row in attempts)
    return {"conditions_sha256": conditions,
            **{name: _summarize(jobs, rows[name]) for name, jobs in arms.items()}}
