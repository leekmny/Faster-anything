"""ApplicationService operations available before the team modules are connected."""

from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import JsonValue

from fasteranything.ai import AccountInfo, CodexProvider, ProviderError
from fasteranything.backends import BackendRegistry, RustBackend
from fasteranything.doctor import inspect_tools
from fasteranything.execution import LocalExecutionService
from fasteranything.profiling import analyze_project
from .service import Payload, ServiceReply


def _reply(**data: JsonValue) -> ServiceReply:
    return {"fixture": False, "data": data}


class LocalApplicationService:
    """The caller owns the provider lifetime. Analysis needs no provider or account."""

    def __init__(self, provider: CodexProvider | None = None) -> None:
        self.provider = provider

    def analyze_project(self, spec: Payload) -> ServiceReply:
        _, tools = inspect_tools(include_provider=False)
        return {"fixture": False, "data": analyze_project(spec, tool_capabilities=tools)}

    def get_capabilities(self) -> ServiceReply:
        _, tools = inspect_tools(include_provider=False)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            slots = BackendRegistry(RustBackend(root, LocalExecutionService(root))).capabilities()
        provider_status = "NOT_CONFIGURED"
        if self.provider is not None:
            account = self.get_connection_status()["data"]
            provider_status = "READY" if account.get("connected") is True else "BLOCKED"
        return _reply(profiling="READY", tools=dict(tools), provider=provider_status,
                      backends={name: slot.status for name, slot in slots.items()},
                      optimization_modes=dict(slots["Rust"].modes), final_evaluation="NOT_CONFIGURED",
                      modules={name: "NOT_CONFIGURED" for name in ("static", "dynamic", "benchmarks")})

    def get_connection_status(self) -> ServiceReply:
        if self.provider is None:
            return self._unconfigured()
        try:
            account = self.provider.read_account()
            return _reply(connected=account is not None, provider="codex",
                          account_id=account.account_id if account else None)
        except ProviderError as exc:
            return _reply(connected=False, status=exc.status, reason=exc.reason, outcome=exc.outcome)

    def begin_login(self) -> ServiceReply:
        if self.provider is None:
            return self._unconfigured()
        try:
            login = self.provider.begin_login()
            if isinstance(login, AccountInfo):
                return _reply(connected=True, account_id=login.account_id)
            return _reply(connected=False, auth_url=login.auth_url, login_id=login.login_id)
        except ProviderError as exc:
            return _reply(status=exc.status, reason=exc.reason, outcome=exc.outcome)

    def logout(self) -> ServiceReply:
        if self.provider is None:
            return self._unconfigured()
        try:
            self.provider.logout()
            return _reply(connected=False)
        except ProviderError as exc:
            return _reply(status=exc.status, reason=exc.reason, outcome=exc.outcome)

    def _unconfigured(self, *args: object, **kwargs: object) -> ServiceReply:
        return _reply(status="NOT_CONFIGURED")

    create_job = start_job = cancel_job = _unconfigured
    subscribe_events = list_jobs = get_job = get_comparison = export_bundle = _unconfigured
    confirm_job_plan = apply_candidate = rollback_candidate = resume_job = clone_job = _unconfigured
