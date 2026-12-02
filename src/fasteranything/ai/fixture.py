"""Offline golden candidates. Generation consumes no model calls or tokens on a provider."""

from collections.abc import Callable
from threading import Event

from .models import CandidateRequest, GeneratedCandidate, ProviderError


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
    _go = {
        "sum_half_floor": """var total int64
for _, x := range xs {
    q := x / 2
    if x < 0 && x % 2 != 0 { q-- }
    total += q
}
return total""",
        "checksum": """value := uint32(2166136261)
for i := int64(0); i < rounds; i++ {
    for _, b := range data { value = (value ^ uint32(b)) * 16777619 }
}
return int64(value)""",
    }
    _cpp = {
        "sum_half_floor": """std::int64_t total = 0;
for (auto x : xs) { total += x / 2 - (x < 0 && x % 2 != 0); }
return total;""",
        "checksum": """std::uint32_t value = 2166136261u;
for (std::int64_t i = 0; i < rounds; ++i) {
    for (auto b : data) { value = (value ^ b) * 16777619u; }
}
return value;""",
    }

    def generate(
        self, request: CandidateRequest, *, model: str | None = None, cancel: Event | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> GeneratedCandidate:
        if cancel is not None and cancel.is_set():
            raise ProviderError("cancelled")
        if model not in (None, self.model):
            raise ProviderError("model_unavailable")
        bodies = {"Rust": self._bodies, "Go": self._go, "C++": self._cpp}[request.language]
        if request.target not in bodies:
            raise ProviderError("fixture_unavailable")
        body = bodies[request.target]
        if on_delta is not None:
            on_delta(body)
        label = self.model if request.language == "Rust" else f"fixture-golden-{request.language}"
        return GeneratedCandidate(body, label, "1.2.0-fixture.3", fixture=True, tokens_used=0)
