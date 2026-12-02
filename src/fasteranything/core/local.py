"""Local application boundary shared by the interactive client and the CLI."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from typing import Any

from fasteranything.ai import AccountInfo, CodexProvider, ModelProvider, ProviderError
from fasteranything.backends import native_registry
from fasteranything.contracts import IntegrityError
from fasteranything.doctor import inspect_tools
from fasteranything.execution import LocalExecutionService
from fasteranything.profiling import analyze_project, verify_analysis
from fasteranything.profiling.project import command_for
from fasteranything.storage import Store
from .adapters import CLIAdapter, ModuleID, PythonAdapter
from .checks import CheckError
from .job_spec import JobSpec
from .optimizer import Optimizer
from .runtime import JobControl, StopJob
from .service import Payload, ServiceReply


def _reply(*, fixture: bool = False, **data: Any) -> ServiceReply:
    return {"fixture": fixture, "data": data}


class LocalApplicationService:
    """The caller owns the provider lifetime. Analysis needs no provider or account."""

    def __init__(self, provider: ModelProvider | None = None, *, state_dir: Path | None = None) -> None:
        self.provider = provider
        default = (Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
                   if os.name == "nt" else Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"))
        self.state_dir = Path(state_dir or os.environ.get("FASTERANYTHING_HOME") or default / "fasteranything")
        self._store: Store | None = None

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(self.state_dir)
        return self._store

    def profile_project(self, spec: Payload) -> ServiceReply:
        options = JobSpec.model_validate(spec)
        python = command_for(options, options.project_path.resolve(strict=True)).interpreter
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            slots = native_registry(root, LocalExecutionService(root), python=python).capabilities()
        return _reply(**analyze_project(options.profile_spec(), tool_capabilities={k: v.status for k, v in slots.items()}))

    def analyze_project(self, spec: Payload) -> ServiceReply:
        job = str(self.create_job(spec)["data"]["job_id"])
        return self._execute(job, analyze_only=True)

    def get_capabilities(self) -> ServiceReply:
        _, tools = inspect_tools(include_provider=False)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            execution = LocalExecutionService(root)
            slots = native_registry(root, execution).capabilities()
            names: tuple[ModuleID, ...] = ("static", "dynamic", "benchmarks")
            transports = {k: {"cli": CLIAdapter(k, root, execution).capability(),
                              "python": PythonAdapter(k, root, execution).capability()} for k in names}
            modules = {k: next(status for status in ("READY", "FIXTURE_ONLY", "BLOCKED", "NOT_CONFIGURED")
                               if status in values.values()) for k, values in transports.items()}
        provider_status = "NOT_CONFIGURED"
        if self.provider is not None:
            account = self.get_connection_status()["data"]
            provider_status = "READY" if account.get("connected") is True else "BLOCKED"
        return _reply(profiling="READY", tools=dict(tools), provider=provider_status,
                      backends={name: slot.status for name, slot in slots.items()},
                      optimization_modes={"HYBRID_FUNCTION": "READY", "WHOLE_PROJECT": "UNSUPPORTED"},
                      final_evaluation="READY" if all(v == "READY" for v in modules.values()) else "NOT_CONFIGURED",
                      modules=modules, module_transports=transports)

    def get_connection_status(self) -> ServiceReply:
        if not isinstance(self.provider, CodexProvider):
            return self._unconfigured()
        try:
            account = self.provider.read_account()
            return _reply(connected=account is not None, provider="codex",
                          account_id=account.account_id if account else None)
        except ProviderError as exc:
            return _reply(connected=False, status=exc.status, reason=exc.reason, outcome=exc.outcome)

    def begin_login(self) -> ServiceReply:
        if not isinstance(self.provider, CodexProvider):
            return self._unconfigured()
        try:
            login = self.provider.begin_login()
            if isinstance(login, AccountInfo):
                return _reply(connected=True, account_id=login.account_id)
            return _reply(connected=False, auth_url=login.auth_url, login_id=login.login_id)
        except ProviderError as exc:
            return _reply(status=exc.status, reason=exc.reason, outcome=exc.outcome)

    def logout(self) -> ServiceReply:
        if not isinstance(self.provider, CodexProvider):
            return self._unconfigured()
        try:
            self.provider.logout()
            return _reply(connected=False)
        except ProviderError as exc:
            return _reply(status=exc.status, reason=exc.reason, outcome=exc.outcome)

    def _unconfigured(self, *args: object, **kwargs: object) -> ServiceReply:
        return _reply(status="NOT_CONFIGURED")

    @staticmethod
    def _view(row: dict) -> ServiceReply:
        cp = row["checkpoint"]
        data = {k: row[k] for k in ("job_id", "state", "outcome")}
        for key in ("decision", "budgets", "unavailable_languages", "blocked_attempts"):
            if key in cp:
                data[key] = cp[key]
        return _reply(fixture=bool(row["spec"].get("fixture") or cp.get("fixture")), **data)

    def create_job(self, spec: Payload) -> ServiceReply:
        options = JobSpec.model_validate(spec)
        project = options.project_path.resolve(strict=True)
        if self.state_dir.resolve().is_relative_to(project):
            raise ValueError("job storage must be outside the source project")
        options.project_path = project
        job = spec.get("job_id")
        return self._view(self.store.create(options.model_dump(mode="json", exclude={"job_id"}),
                                            job_id=job if isinstance(job, str) else None))

    def _execute(self, job: str, *, analyze_only: bool = False, plan: dict | None = None,
                 resume: bool = False) -> ServiceReply:
        row = self.store.get(job)
        options = JobSpec.model_validate(row["spec"])
        checkpoint = row["checkpoint"]
        previous_state = row["state"]
        if previous_state == "AWAITING_SELECTION" and not plan:
            raise ValueError("interactive selection requires confirm_job_plan")
        if plan and previous_state != "AWAITING_SELECTION":
            raise ValueError("job is not awaiting a selection")
        self.store.begin(job, resume=resume)
        try:
            started = checkpoint.get("started_at", time())
            policy = options.policy.model_copy(update=(plan or {}).get("policy", {}))
            if checkpoint.get("policy") and not plan:
                policy = options.policy.model_validate(checkpoint["policy"])
            with JobControl(self.store, job, started + policy.wall_seconds) as control:
                engine = Optimizer(self.store, job, self.provider, control)
                if not analyze_only:
                    engine.cp.update(started_at=started, fixture=engine.fixture)
                try:
                    if analyze_only:
                        analysis = engine.profile()
                        engine.state("AWAITING_SELECTION")
                        return _reply(**analysis, job_id=job, state="AWAITING_SELECTION")
                    decision = engine.run(plan, resuming=resume)
                    control.check()
                except StopJob as exc:
                    decision = {**engine.cp.get("frozen", {}), "outcome": exc.outcome,
                                "reason": exc.reason, "fixture": engine.fixture}
                except CheckError as exc:
                    outcome = "BLOCKED" if exc.capability in ("NOT_CONFIGURED", "BLOCKED") else "ERROR"
                    if exc.exit_code == 4:
                        outcome = "INTERRUPTED"
                    decision = {**engine.cp.get("frozen", {}), "outcome": outcome,
                                "reason": exc.diagnostic, "fixture": engine.fixture}
                engine.cp["budgets"] = engine.budgets()
                engine.cp["decision"] = decision
                if self.store.state(job) != "CANCELLED":
                    self.store.finish(job, decision, engine.cp)
        except (OSError, ValueError, InterruptedError) as exc:
            if self.store.state(job) != "CANCELLED":
                cp = self.store.get(job)["checkpoint"]
                reason = ("EVIDENCE_INTEGRITY_ERROR" if isinstance(exc, IntegrityError) else
                          "EXECUTION_CANCELLED" if isinstance(exc, InterruptedError) else type(exc).__name__)
                outcome = "INTERRUPTED" if isinstance(exc, InterruptedError) else "ERROR"
                decision = {**cp.get("frozen", {}), "outcome": outcome, "reason": reason,
                            "fixture": bool(options.fixture)}
                cp["decision"] = decision
                self.store.finish(job, decision, cp)
        finally:
            self.store.end(job)
        return self.get_job(job)

    def start_job(self, job_id: str) -> ServiceReply:
        return self._execute(job_id)

    def confirm_job_plan(self, job_id: str, selected_targets: list[str],
                         language_overrides: dict[str, str], policy: Payload) -> ServiceReply:
        if not selected_targets:
            raise ValueError("select at least one target")
        from .repair import Policy
        Policy.model_validate({**self.store.get(job_id)["spec"]["policy"], **policy})
        return self._execute(job_id, plan={"selected_targets": selected_targets,
                             "language_overrides": language_overrides, "policy": policy})

    def resume_job(self, job_id: str) -> ServiceReply:
        return self._execute(job_id, resume=True)

    def cancel_job(self, job_id: str) -> ServiceReply:
        return self._view(self.store.cancel(job_id))

    def clone_job(self, job_id: str, overrides: Payload) -> ServiceReply:
        spec = {**self.store.get(job_id)["spec"], **overrides}
        options = JobSpec.model_validate(spec)
        if self.state_dir.resolve().is_relative_to(options.project_path.resolve(strict=True)):
            raise ValueError("job storage must be outside the source project")
        return self._view(self.store.clone(job_id, {**overrides, "project_path": str(options.project_path.resolve())}))

    def list_jobs(self) -> ServiceReply:
        return _reply(jobs=[self._view(row)["data"] for row in self.store.list()])

    def get_job(self, job_id: str) -> ServiceReply:
        return self._view(self.store.get(job_id))

    def subscribe_events(self, job_id: str, after_sequence: int = 0) -> ServiceReply:
        return _reply(events=self.store.events(job_id, after_sequence))

    def get_comparison(self, job_id: str) -> ServiceReply:
        view = self.get_job(job_id)
        return _reply(fixture=view["fixture"], **view["data"], attempts=self.store.records(job_id, "attempt"),
                      benchmarks=[r["response"]["payload"] for r in self.store.records(job_id, "benchmark")
                                  if r["request"]["payload"]["operation"] == "run"])

    def export_bundle(self, job_id: str, format: str = "json") -> ServiceReply:
        exported = self.store.export(job_id, format=format)
        return _reply(fixture=bool(exported["report"]["fixture"]), **exported)

    def apply_candidate(self, job_id: str, candidate_id: str, dry_run: bool = False) -> ServiceReply:
        from fasteranything.contracts import load_strict_json, verify_files
        from fasteranything.contracts.models import FileDigest
        row = self.store.get(job_id)
        project = Path(row["spec"]["project_path"])
        if analysis := row["checkpoint"].get("analysis"):
            root = self.store.workspace(job_id)
            file = FileDigest.model_validate(analysis)
            verify_files(root, [file])
            verify_analysis(project, load_strict_json((root / file.path).read_bytes()))
        return _reply(**self.store.apply(job_id, candidate_id, project, dry_run=dry_run))

    def rollback_candidate(self, job_id: str, apply_record_id: str) -> ServiceReply:
        project = Path(self.store.get(job_id)["spec"]["project_path"])
        return _reply(**self.store.rollback(job_id, apply_record_id, project))
