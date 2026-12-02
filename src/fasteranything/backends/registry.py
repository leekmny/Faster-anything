"""Backend operations and explicit reservations for later language implementations."""

from dataclasses import dataclass, field
from typing import Any, Protocol

from fasteranything.contracts.models import BuildResult, CandidateArtifact


@dataclass(frozen=True)
class BackendCapability:
    language: str
    status: str
    reasons: tuple[str, ...]
    modes: dict[str, str]
    toolchain: dict[str, str] = field(default_factory=dict)


class TargetBackend[Candidate, **PrepareArgs](Protocol):
    @property
    def language(self) -> str: ...

    def capabilities(self) -> BackendCapability: ...
    def prepare(self, *args: PrepareArgs.args, **kwargs: PrepareArgs.kwargs) -> Candidate: ...
    def build(self, prepared: Candidate, *, cancel_token: str | None = None) -> BuildResult: ...
    def create_invocation(self, artifact: CandidateArtifact) -> str: ...
    def describe_artifact(self, prepared: Candidate) -> CandidateArtifact: ...
    def cleanup(self, prepared: Candidate) -> None: ...


class BackendRegistry:
    _reserved = {
        "Go": ("NOT_CONFIGURED", "backend not registered"),
        "C++": ("NOT_CONFIGURED", "backend not registered"),
        **dict.fromkeys(("Zig", "Nim", "Mojo", "Julia"), ("UNSUPPORTED", "no implementation")),
    }

    def __init__(self, *backends: TargetBackend[Any, ...]):
        self._backends: dict[str, TargetBackend[Any, ...]] = {}
        for backend in backends:
            self.register(backend)

    def register(self, backend: TargetBackend[Any, ...]) -> None:
        key = backend.language.casefold()
        if key in self._backends:
            raise ValueError(f"{backend.language} backend already registered")
        self._backends[key] = backend

    def get(self, language: str) -> TargetBackend[Any, ...]:
        try:
            return self._backends[language.casefold()]
        except KeyError as exc:
            status = next((state for name, (state, _) in self._reserved.items()
                           if name.casefold() == language.casefold()), "UNSUPPORTED")
            raise ValueError(f"{status} backend: {language}") from exc

    def capabilities(self) -> dict[str, BackendCapability]:
        slots = {
            language: BackendCapability(
                language, status, (reason,),
                {"WHOLE_PROJECT": "UNSUPPORTED", "HYBRID_FUNCTION": status},
            )
            for language, (status, reason) in self._reserved.items()
        }
        slots.update({b.language: b.capabilities() for b in self._backends.values()})
        return slots
