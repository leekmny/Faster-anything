"""Porting input, unverified generated source, and the provider boundary."""

from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event
from typing import Any, Literal, Protocol
import webbrowser

PROMPT_VERSION = "1.2.0-rust-body.1"


class ProviderError(Exception):
    """A public reason code. Remote messages can contain account details or paths."""

    def __init__(self, reason: str):
        self.reason = reason
        if reason == "cancelled":
            self.status, self.outcome = "cancelled", "CANCELLED"
        elif reason == "invalid_output":
            self.status, self.outcome = "generation_error", "ERROR"
        else:
            self.status, self.outcome = "provider_error", "BLOCKED"
        super().__init__(reason)


@dataclass(frozen=True)
class ServerInfo:
    cli_version: str
    protocol: str = "v2"


@dataclass(frozen=True)
class AccountInfo:
    account_id: str
    kind: str
    plan: str | None


@dataclass(frozen=True)
class LoginAttempt:
    login_id: str
    auth_url: str = field(repr=False)
    _cancelled: Event = field(default_factory=Event, repr=False, compare=False)

    def open_browser(self) -> bool:
        """Open the official callback flow only when the UI requests it."""
        return webbrowser.open(self.auth_url)


@dataclass(frozen=True)
class ModelInfo:
    id: str
    model: str
    is_default: bool


@dataclass(frozen=True)
class CandidateRequest:
    target: str
    python_source: str
    rust_signature: str
    semantic_contract: str = ""
    language: Literal["Rust", "Go", "C++"] = "Rust"
    public_feedback: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GeneratedCandidate:
    rust_body: str
    model: str
    prompt_version: str
    fixture: bool
    tokens_used: int | None = None

    @property
    def body(self) -> str:
        return self.rust_body  # Preserve the Stage 2 constructor and field.


class ModelProvider(Protocol):
    @property
    def fixture(self) -> bool: ...

    def generate(
        self, request: CandidateRequest, *, model: str | None = None, cancel: Event | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> GeneratedCandidate: ...
