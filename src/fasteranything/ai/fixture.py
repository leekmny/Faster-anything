"""Explicit, offline implementations for the two Stage 2 golden workloads."""

from collections.abc import Callable
from threading import Event

from .models import PROMPT_VERSION, CandidateRequest, GeneratedCandidate, ProviderError


class FixtureModelProvider:
    fixture = True
    model = "fixture-golden-rust"
    _bodies = {
        "sum_half_floor": "xs.into_iter().map(|x| x.div_euclid(2)).sum()",
        "checksum": """let mut value: u32 = 2166136261;
for _ in 0..rounds {
    for &byte in data {
        value = (value ^ u32::from(byte)).wrapping_mul(16777619);
    }
}
i64::from(value)""",
    }

    def generate(
        self, request: CandidateRequest, *, model: str | None = None, cancel: Event | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> GeneratedCandidate:
        if cancel is not None and cancel.is_set():
            raise ProviderError("cancelled")
        if model not in (None, self.model):
            raise ProviderError("model_unavailable")
        if request.target not in self._bodies:
            raise ProviderError("fixture_unavailable")
        body = self._bodies[request.target]
        if on_delta is not None:
            on_delta(body)
        return GeneratedCandidate(body, self.model, PROMPT_VERSION, fixture=True)
