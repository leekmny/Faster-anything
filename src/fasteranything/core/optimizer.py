"""Execute one bounded experiment, committing the call reservation before contacting a provider."""

from dataclasses import asdict
from functools import cached_property
from time import monotonic, time
from typing import Any

from fasteranything.ai import CandidateRequest, FixtureModelProvider, ModelProvider, ProviderError
from fasteranything.backends import RustSignature, native_declaration, native_registry, prepare_native
from fasteranything.contracts import (
    CandidateArtifact, IntegrityError, ProjectManifest, SemanticContract,
    compute_request_sha256, load_strict_json, verify_files,
)
from fasteranything.contracts.models import BenchmarkResult, DynamicComparisonResult, FileDigest
from fasteranything.porting.evaluation import evaluate_entrypoint, prepare_install
from fasteranything.porting.workload import Workload
from fasteranything.profiling import analyze_project, verify_analysis
from fasteranything.profiling.adapter import CProfileAdapter
from fasteranything.profiling.project import command_for
from fasteranything.storage import Store
from .checks import CheckError, Exchange, ModuleChecks
from .decision import confirm, freeze
from .job_spec import JobSpec, publish, stage_experiment
from .repair import Failure, Policy, RepairQueue, public_counterexample
from fasteranything.storage._files import clean
from .runtime import JobControl, JobExecution, StopJob

LANGUAGES = {"rust": "Rust", "go": "Go", "c++": "C++", "cpp": "C++"}


def _references(exchange: Exchange) -> dict:
    ref = {"request_file": exchange.request_file.model_dump(), "response_file": exchange.response_file.model_dump()}
    if exchange.prepared:
        ref["prepared"] = _references(exchange.prepared)
    return ref


def _restore(checks: ModuleChecks, ref: dict) -> Exchange:
    prepared = _restore(checks, ref["prepared"]) if "prepared" in ref else None
    return checks.restore(FileDigest.model_validate(ref["request_file"]),
                          FileDigest.model_validate(ref["response_file"]), prepared=prepared)


class Rejected(Exception):
    def __init__(self, kind: Failure, public: dict):
        self.kind, self.public = kind, public
        super().__init__(kind)


class Optimizer:
    def __init__(self, store: Store, job: str, provider: ModelProvider | None, control: JobControl):
        self.store, self.job, self.control = store, job, control
        entry = store.get(job)
        self.cp = entry["checkpoint"]
        self.spec = JobSpec.model_validate({**entry["spec"], "job_id": job})
        self.root = store.workspace(job)
        self.provider = (FixtureModelProvider() if self.spec.fixture and (not provider or not provider.fixture)
                         else provider)
        self.fixture = bool(self.cp.get("fixture") or self.spec.fixture or self.provider and self.provider.fixture)
        project = self.spec.project_path.resolve(strict=True)
        if self.root.is_relative_to(project):
            raise ValueError("job storage must be outside the source project")
        self.python = command_for(self.spec, project).interpreter
        self.execution = JobExecution(self.root, control, self.python)
        self.registry = native_registry(self.root, self.execution, python=self.python)
        self.policy = Policy.model_validate(self.cp.get("policy", self.spec.policy.model_dump()))
        self.checks: dict[str, ModuleChecks] = {}
        self.selections: dict[str, dict[str, Any]] = {}

    @cached_property
    def slots(self):
        return self.registry.capabilities()

    def state(self, name: str) -> None:
        self.control.check()
        self.store.transition(self.job, name, checkpoint=self.cp)

    def save(self) -> None:
        self.store.checkpoint(self.job, self.cp)

    def read(self, ref: dict) -> Any:
        file = FileDigest.model_validate(ref)
        verify_files(self.root, [file])
        return load_strict_json((self.root / file.path).read_bytes())

    def profile(self) -> dict:
        if "analysis" in self.cp:
            analysis = self.read(self.cp["analysis"])
            verify_analysis(self.spec.project_path, analysis)
            return analysis
        self.state("PROFILING")
        slots = self.slots
        profile = CProfileAdapter(execution_factory=lambda root: JobExecution(root, self.control, self.python))
        analysis = analyze_project(self.spec.profile_spec(), profiler=profile,
                                   tool_capabilities={k: v.status for k, v in slots.items()})
        if not analysis["profile"]["execution"]["evidence_complete"]:
            raise StopJob("ERROR", "ORIGINAL_WORKLOAD_FAILED")
        self.cp["analysis"] = publish(self.root, "analysis.json", analysis).model_dump()
        self.save()
        return analysis

    def configure(self, analysis: dict, plan: dict | None) -> list[tuple[str, str]]:
        choices = {s["target"]: s for s in analysis["selections"]}
        requested = (plan or {}).get("selected_targets") or self.spec.targets
        if not requested:
            observed = {r["target"]: r for r in analysis["profile"]["functions"]}
            supported = [k for k, s in choices.items() if s["supported"] and observed.get(k, {}).get("calls")]
            requested = sorted(supported, key=lambda k: (-observed[k]["self_seconds"], k))[:1]
        for name in requested:
            matches = [k for k, row in choices.items() if k == name or row["qualname"] == name]
            if len(matches) != 1:
                raise ValueError("unknown or ambiguous selected target")
            self.selections[matches[0]] = choices[matches[0]]
        overrides = (plan or {}).get("language_overrides", self.spec.language_overrides)
        known_names = {s["qualname"] for s in self.selections.values()} | self.selections.keys()
        if set(overrides) - known_names:
            raise ValueError("language override refers to an unselected target")
        self.manifest = ProjectManifest.model_validate(analysis["project_manifest"])
        self.manifest.interpreter = self.python
        if "experiment" in self.cp:
            verify_files(self.root, [FileDigest.model_validate(self.cp["experiment"])])
        snapshot, experiment = stage_experiment(self.root, self.spec, analysis,
                                                list(self.selections), self.policy)
        if self.cp.get("experiment", experiment.model_dump()) != experiment.model_dump():
            raise IntegrityError("experiment recipe changed after checkpoint")
        self.cp["experiment"] = experiment.model_dump()
        self.store.record(self.job, "source_snapshot", "source", snapshot.model_dump(mode="json"))
        self.source = {f.path.removeprefix("source/"): f for f in snapshot.files}
        caps = self.slots
        report = analysis["language_recommendation_report"]
        pairs = []
        excluded = {}
        for target, row in self.selections.items():
            override = overrides.get(target, overrides.get(row["qualname"]))
            recommended = list(report["recommendations"][target])
            for key, previous_reason in report["excluded"][target].items():
                label = LANGUAGES.get(key)
                if label and "tools" in previous_reason and caps[label].status == "READY":
                    recommended.append(label)
            requested_langs = [override] if override else self.spec.languages or recommended
            if any(lang.lower() not in {*LANGUAGES, "python"} for lang in requested_langs):
                raise ValueError("unknown target language")
            enabled = [LANGUAGES[lang.lower()] for lang in requested_langs if lang.lower() != "python"]
            contract = SemanticContract.model_validate(row["semantic_contract"])
            try:
                RustSignature.from_source(row["source"], row["qualname"], contract)
                unsupported = row["reasons"] if not row["supported"] else []
            except ValueError as error:
                unsupported = [str(error)]
            self.checks[target] = ModuleChecks(self.root, self.execution, job_id=self.job,
                scope="HYBRID_FUNCTION:" + ",".join(self.selections), source=snapshot, contract=contract,
                fixture=self.spec.fixture, fixture_case=self.spec.fixture_case,
                transport=self.spec.module_transport, cancel_token=self.job,
                timeout_ms=self.spec.timeout_ms, experiment=experiment)
            self.store.record(self.job, "target", compute_request_sha256(target), {
                "target": target, "semantic_contract": contract.model_dump(mode="json")})
            for language in enabled:
                if caps[language].status != "READY" or unsupported:
                    excluded[language] = list(caps[language].reasons) or unsupported
                else:
                    pairs.append((target, language))
        if not pairs:
            for name, cap in caps.items():
                if name in LANGUAGES.values() and cap.status == "BLOCKED":
                    excluded.setdefault(name, list(cap.reasons))
        self.cp["unavailable_languages"] = excluded
        self.save()
        return pairs

    def modules_ready(self) -> None:
        first = next(iter(self.checks.values()))
        missing = [m for m, adapter in first.adapters.items()
                   if adapter.capability() != ("FIXTURE_ONLY" if self.spec.fixture else "READY")]
        if missing:
            raise StopJob("BLOCKED", "MODULES_UNAVAILABLE:" + ",".join(missing))

    def exchange(self, result: Exchange, phase: str, *, checkpoint_key: str | None = None) -> dict:
        if result.prepared:
            self.exchange(result.prepared, phase)
        kind = {"static": "static_result", "dynamic": "dynamic_result", "benchmarks": "benchmark"}
        ref = _references(result)
        if checkpoint_key:
            self.cp[checkpoint_key] = ref
        self.store.record(self.job, kind[result.response.module_id], result.request.request_id, {
            "request": result.request.model_dump(mode="json"), "response": result.response.model_dump(mode="json"),
            "phase": phase, "request_file": result.request_file.model_dump(),
            "response_file": result.response_file.model_dump()}, checkpoint=self.cp if checkpoint_key else None)
        return ref

    def workload(self, target: str) -> Workload:
        row = self.selections[target]
        return Workload(self.spec.project_path.resolve(), self.root, self.manifest, row["file"],
                        row["qualname"], self.spec.env, self.spec.stdin.encode(), self.spec.timeout_ms)

    def attempt(self, queue: RepairQueue, task: dict, record: dict) -> dict | None:
        target, language = task["target"], task["language"]
        checks, row = self.checks[target], self.selections[target]
        backend = self.registry.get(language)
        signature = RustSignature.from_source(row["source"], row["qualname"], checks.contract)
        if task["repair"]:
            self.state("REPAIRING")
        self.state("GENERATING")
        previous = task.get("previous_source")
        feedback = dict(task["feedback"])
        if previous:
            feedback["previous_body"] = self.read(previous)["body"]
        # An in-flight call never replays on restart. A released reservation with a stored
        # body resumes the build/validation stages without another call.
        if self.cp.get("generated"):
            generated = self.read(self.cp["generated"])
        else:
            self.require_provider()
            assert self.provider is not None
            with self.execution.acquire_exclusive_benchmark_slot(self.job):
                started = monotonic()
                candidate = self.provider.generate(CandidateRequest(
                    row["qualname"], row["source"], native_declaration(language, signature),
                    checks.contract.model_dump_json(), language=language, public_feedback=feedback),
                    model=self.spec.model, cancel=self.control.cancel)
            if candidate.fixture != self.provider.fixture:
                raise IntegrityError("generation evidence has unexpected fixture provenance")
            generated = {"body": candidate.body, "model": candidate.model,
                         "prompt_version": candidate.prompt_version, "fixture": candidate.fixture,
                         "tokens_used": candidate.tokens_used, "generation_ms": (monotonic() - started) * 1000}
            self.cp["generated"] = publish(self.root, f"generated/{task['number']}.json", generated).model_dump()
            self.save()
        record.update(tokens_used=0 if task.get("saved_body") else generated["tokens_used"], model=generated["model"])
        record["generation_ms"] = 0 if task.get("saved_body") else generated.get("generation_ms")
        task["previous_source"] = self.cp["generated"]
        if not task.get("source_registered"):
            if not queue.register_source(task, generated["body"]):
                record["stop_reason"] = "duplicate_source"
                return None
            task["source_registered"] = True
        self.state("BUILDING")
        try:
            prepared = prepare_native(backend, signature=signature, body=generated["body"],
                source=self.source[row["file"]], semantic_contract=checks.contract, model=generated["model"],
                prompt_version=generated["prompt_version"], fixture=generated["fixture"])
        except IntegrityError:
            raise
        except ValueError as exc:
            raise Rejected("compile_error", {"diagnostics": [str(exc)]}) from exc
        build_started = monotonic()
        try:
            build = backend.build(prepared, cancel_token=self.job)
        finally:
            backend.cleanup(prepared)
        record["build_ms"] = (monotonic() - build_started) * 1000
        record["candidate_id"] = build.candidate_id
        self.store.record(self.job, "build", build.candidate_id, build.model_dump(mode="json"))
        if build.status == "CANCELLED":
            raise StopJob("CANCELLED", "BUILD_CANCELLED")
        if build.status != "BUILT":
            raise Rejected("infrastructure_error" if build.status == "BLOCKED" else "compile_error",
                           {"diagnostics": build.diagnostics})
        artifact = backend.describe_artifact(prepared)
        backend.create_invocation(artifact)
        self.store.record(self.job, "candidate", artifact.candidate_id, artifact.model_dump(mode="json"))
        self.state("STATIC_CHECKING")
        static = checks.static(artifact)
        static_ref = self.exchange(static, "public_repair")
        if static.response.status not in ("PASS", "INDETERMINATE"):
            if static.response.status in ("ERROR", "UNSUPPORTED"):
                raise Rejected("infrastructure_error", {"code": "STATIC_UNAVAILABLE"})
            raise Rejected("static_violation", {"diagnostics": static.response.payload.get(
                "blocking_diagnostics", static.response.diagnostics)})
        static_data = static.response.payload
        if (not static_data.get("required_checks_complete") or static_data.get("blocking_diagnostics")
                or static.response.status == "INDETERMINATE" and not static_data.get("obligations")):
            raise Rejected("static_violation", {"code": "INCOMPLETE_STATIC_CHECKS"})
        self.state("DYNAMIC_CHECKING")
        workload = self.workload(target)
        observed, failure, feedback = evaluate_entrypoint(workload, self.execution, artifact)
        counts = asdict(observed)
        receipt = publish(self.root, f"observations/{artifact.candidate_id}.json", counts)
        record.update(counts, native_receipt=receipt.model_dump())
        if failure:
            if failure == "dynamic_mismatch":
                feedback["contract"] = checks.contract.contract_id
            raise Rejected(failure, feedback)
        dynamic = checks.dynamic(artifact, static, phase="public_repair")
        dynamic_ref = self.exchange(dynamic, "public_repair")
        if dynamic.response.status != "PASS":
            if dynamic.response.status in ("ERROR", "UNSUPPORTED"):
                raise Rejected("infrastructure_error", {"code": "DYNAMIC_UNAVAILABLE"})
            cases = (DynamicComparisonResult.model_validate(dynamic.response.payload).counterexamples
                     if dynamic.response.status == "FAIL" else [])
            raise Rejected("dynamic_mismatch", {
                "contract": checks.contract.contract_id,
                "counterexample": public_counterexample(cases, [p.name for p in signature.parameters])})
        self.store.prepare_patch(self.job, artifact.candidate_id, prepare_install(workload, artifact))
        record["valid"] = True
        return {"target": target, "artifact": artifact.model_dump(mode="json"),
                "static": static_ref, "dynamic": dynamic_ref, "task": task}

    def trials(self, queue: RepairQueue) -> None:
        while True:
            task = self.cp.get("active")
            if not task:
                task = queue.reserve()
                if not task:
                    return
                self.cp["active"] = task
                if task.get("saved_body"):
                    self.cp["generated"] = task["saved_body"]
                self.save()
            started = monotonic()
            record = {k: task[k] for k in ("target", "language", "initial", "repair", "number")}
            record.update(valid=False, tokens_used=None, error_type=None, model_call=not task.get("saved_body"))
            reason = None
            try:
                valid = self.attempt(queue, task, record)
                if valid:
                    self.cp["valid"][valid["artifact"]["candidate_id"]] = valid
            except Rejected as exc:
                reason = exc
            except ProviderError as exc:
                self.control.check()
                if exc.outcome == "CANCELLED":
                    raise StopJob("CANCELLED", "PROVIDER_CANCELLED") from exc
                reason = Rejected("provider_error", {"code": exc.reason})
            except CheckError as exc:
                if exc.exit_code in (2, 3):
                    raise IntegrityError("invalid module protocol or evidence") from exc
                self.control.check()
                if exc.exit_code == 4:
                    raise StopJob("INTERRUPTED", "MODULE_CANCELLED_OR_TIMED_OUT") from exc
                reason = Rejected("infrastructure_error", {"code": exc.diagnostic})
            if reason:
                pending = list(queue.data["pending"])
                public = clean(reason.public)
                if isinstance(public.get("diagnostics"), list):
                    public["diagnostics"] = [str(d)[:400] for d in public["diagnostics"][:8]]
                record.update(error_type=reason.kind, public_feedback=public,
                              stop_reason=queue.failure(task, reason.kind, public))
                if reason.kind == "provider_error" and reason.public.get("code") != "fixture_unavailable":
                    queue.data["pending"].clear()
                if reason.kind in ("provider_error", "infrastructure_error"):
                    self.cp.setdefault("blocked_attempts", []).append(reason.public)
                    retry = dict(task)
                    if self.cp.get("generated"):
                        retry.update(saved_body=self.cp["generated"], retry=task.get("retry", 0) + 1)
                    deferred = self.cp.setdefault("deferred", [])
                    deferred.extend([retry, *(t for t in pending if t not in queue.data["pending"])])
            record["elapsed_ms"] = (monotonic() - started) * 1000
            self.cp.pop("active", None)
            self.cp.pop("generated", None)
            key = str(task["number"]) + (f".retry{task['retry']}" if task.get("retry") else "")
            self.store.record(self.job, "attempt", key, record, checkpoint=self.cp)

    def candidates(self, checks: ModuleChecks) -> list[CandidateArtifact]:
        artifacts = []
        for entry in self.cp["valid"].values():
            static = _restore(checks, entry["static"])
            dynamic = _restore(checks, entry["dynamic"])
            checks.register_correctness(static, dynamic)
            artifact = CandidateArtifact.model_validate(entry["artifact"])
            if artifact.provenance and artifact.provenance.fixture:
                self.fixture = self.cp["fixture"] = True
            artifacts.append(artifact)
        return artifacts

    def selection(self, queue: RepairQueue, checks: ModuleChecks) -> dict | None:
        artifacts = self.candidates(checks)
        self.state("BENCHMARKING")
        selection = checks.benchmark(artifacts, phase="selection")
        ref = self.exchange(selection, "selection")
        self.require_measurement(selection)
        measured = BenchmarkResult.model_validate(selection.response.payload)
        metrics = {k: v.model_dump(mode="json") for k, v in measured.metrics.items()}
        for artifact in artifacts:
            cid = artifact.candidate_id
            if cid in self.cp["performance_reviewed"]:
                continue
            self.cp["performance_reviewed"].append(cid)
            row = metrics[cid]
            interval = row["workload_ci95"]
            if row["sufficient_samples"] and interval and interval[1] < self.policy.threshold:
                task = self.cp["valid"][cid]["task"]
                public = {"threshold": self.policy.threshold, "workload_median_ns": row["workload_median_ns"]}
                status = queue.failure(task, "performance_no_gain", public)
                self.store.event(self.job, "performance_no_gain", {"candidate_id": cid, "reason": status, **public})
        if queue.data["pending"] and queue.data["calls"] < self.policy.max_model_calls:
            self.save()
            return None
        self.state("SELECTING_WINNER")
        selected = freeze(metrics, [a.candidate_id for a in artifacts], measured.environment_fingerprint or "",
                          measured.ranking_uncertain is not False)
        self.cp.update(frozen=selected, selection=ref)
        self.store.record(self.job, "decision", "frozen", selected, checkpoint=self.cp)
        return selected

    @staticmethod
    def require_measurement(exchange: Exchange) -> None:
        status = exchange.response.status
        if status == "INCONCLUSIVE":
            raise StopJob("INCONCLUSIVE", "INSUFFICIENT_BENCHMARK_EVIDENCE")
        if status == "CANCELLED":
            raise StopJob("CANCELLED", "BENCHMARK_CANCELLED")
        if status != "COMPLETED" or exchange.request.payload["operation"] != "run":
            raise StopJob("BLOCKED" if status == "UNSUPPORTED" else "ERROR", "BENCHMARK_UNAVAILABLE")

    def final(self, frozen: dict, checks: ModuleChecks) -> dict:
        self.state("FINAL_CONFIRMATION")
        entry = self.cp["valid"][frozen["candidate_id"]]
        artifact = CandidateArtifact.model_validate(entry["artifact"])
        checker = self.checks[entry["target"]]
        static = _restore(checker, entry["static"])
        public = _restore(checker, entry["dynamic"])
        checker.register_correctness(static, public)
        checks.register_selection(_restore(checks, self.cp["selection"]))
        if "final_dynamic" in self.cp:
            dynamic = _restore(checker, self.cp["final_dynamic"])
        else:
            dynamic = checker.dynamic(artifact, static, phase="final_confirmation")
            self.exchange(dynamic, "final_confirmation", checkpoint_key="final_dynamic")
        if dynamic.response.status != "PASS":
            status = dynamic.response.status
            outcome = {"UNSUPPORTED": "BLOCKED", "ERROR": "ERROR"}.get(str(status), "INCONCLUSIVE")
            return {**frozen, "outcome": outcome, "reason": "INDEPENDENT_BEHAVIOR_FAILED",
                    "improvement_confirmed": False, "fixture": self.fixture}
        checks.register_correctness(static, dynamic)
        if "final_benchmark" in self.cp:
            run = _restore(checks, self.cp["final_benchmark"])
        else:
            run = checks.benchmark([artifact], phase="final_confirmation")
            self.exchange(run, "final_confirmation", checkpoint_key="final_benchmark")
        self.require_measurement(run)
        measured = BenchmarkResult.model_validate(run.response.payload)
        metrics = {k: v.model_dump(mode="json") for k, v in measured.metrics.items()}
        return confirm(frozen, metrics, measured.environment_fingerprint or "",
                       threshold=self.policy.threshold, fixture=self.fixture)

    def require_provider(self) -> None:
        if self.provider is None:
            raise StopJob("BLOCKED", "PROVIDER_NOT_CONFIGURED")
        if self.policy.token_limit is not None and not isinstance(self.provider, FixtureModelProvider):
            raise StopJob("BLOCKED", "PROVIDER_CANNOT_ENFORCE_TOKEN_LIMIT")

    def run(self, plan: dict | None = None, *, resuming: bool = False) -> dict:
        if plan:
            self.cp["plan"] = plan
        plan = self.cp.get("plan", {})
        self.policy = Policy.model_validate({**self.spec.policy.model_dump(), **plan.get("policy", {})})
        self.cp["policy"] = self.policy.model_dump()
        if "queue" not in self.cp and self.policy.token_limit is not None:
            self.require_provider()
        analysis = self.profile()
        pairs = self.configure(analysis, plan)
        if not self.checks or not pairs and not self.cp.get("valid"):
            raise StopJob("BLOCKED", "NO_EXECUTABLE_TARGET_OR_BACKEND")
        if "queue" not in self.cp:
            self.require_provider()
        self.modules_ready()
        if "queue" not in self.cp:
            try:
                self.cp["queue"] = RepairQueue.new(pairs, self.policy).data
            except ValueError as exc:
                raise StopJob("BLOCKED", "INSUFFICIENT_BUDGET_FOR_ENABLED_LANGUAGES") from exc
            self.cp.update(valid={}, performance_reviewed=[])
            self.save()
        queue = RepairQueue(self.policy, self.cp["queue"])
        if resuming and self.cp.get("deferred") and not self.cp.get("frozen"):
            waiting = self.cp.pop("deferred")
            queue.data["pending"] = sorted(waiting, key=lambda t: not t.get("saved_body")) + queue.data["pending"]
            self.cp.pop("blocked_attempts", None)
            self.save()
        compare_checks = next(iter(self.checks.values()))
        if self.cp.get("active") and not self.cp.get("generated"):
            # The previous process may have paid for a turn without recording its response.
            lost = self.cp.pop("active")
            self.store.event(self.job, "unobserved_call", {"number": lost["number"], "reason": "INTERRUPTED"})
            self.cp.setdefault("unobserved_calls", []).append(lost["number"])
            if queue.data["calls"] < self.policy.max_model_calls:
                queue.data["pending"].append(lost)
            self.save()
        while not self.cp.get("frozen"):
            self.trials(queue)
            if not self.cp["valid"]:
                if self.cp.get("blocked_attempts"):
                    raise StopJob("BLOCKED", "PROVIDER_OR_INFRASTRUCTURE_UNAVAILABLE")
                if self.cp.get("unobserved_calls"):
                    raise StopJob("INCONCLUSIVE", "INTERRUPTED_CALL_WITHOUT_OBSERVED_RESULT")
                return {"candidate_id": None, "outcome": "NO_VALID_CANDIDATE", "fixture": self.fixture,
                        "reason": "NO_CORRECT_NATIVE_CANDIDATE"}
            self.selection(queue, compare_checks)
        self.candidates(compare_checks)
        decision = self.final(self.cp["frozen"], compare_checks)
        verify_analysis(self.spec.project_path, analysis)
        return decision

    def budgets(self) -> dict:
        records = [r for r in self.store.records(self.job, "attempt") if r.get("model_call", True)]
        known = [r["tokens_used"] for r in records if r.get("tokens_used") is not None]
        initials: dict[str, set[int]] = {}
        repairs: dict[str, int] = {}
        for row in records:
            initials.setdefault(row["language"], set()).add(row["initial"])
            lineage = f"{row['language']}:{row['target']}:{row['initial']}"
            repairs[lineage] = max(repairs.get(lineage, 0), row["repair"])
        return {"model_calls": {"limit": self.policy.max_model_calls, "enforced": True,
                    "observable": not self.cp.get("unobserved_calls"), "used": self.cp.get("queue", {}).get("calls", 0),
                    "observed": len(records), "unobserved": self.cp.get("unobserved_calls", [])},
                "wall_seconds": {"limit": self.policy.wall_seconds, "enforced": True, "observable": True,
                    "used": max(0.0, time() - self.cp.get("started_at", time()))},
                "tokens": {"limit": self.policy.token_limit,
                    "enforced": isinstance(self.provider, FixtureModelProvider),
                    "observable": isinstance(self.provider, FixtureModelProvider) or bool(known and len(known) == len(records)),
                    "used": sum(known) if isinstance(self.provider, FixtureModelProvider)
                            or known and len(known) == len(records) else None},
                "initial_per_language": {"limit": self.policy.initial_per_language, "enforced": True,
                    "observable": True, "used": {k: len(v) for k, v in initials.items()}},
                "repairs_per_candidate": {"limit": self.policy.max_repairs, "enforced": True,
                    "observable": True, "used": repairs}}
