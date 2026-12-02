"""Target backend registry and the Stage 2 Rust implementation."""

from .registry import BackendCapability, BackendRegistry, TargetBackend
from .rust import PreparedCandidate, RustBackend
from .signature import RustSignature

__all__ = [
    "BackendCapability", "BackendRegistry", "PreparedCandidate", "RustBackend", "RustSignature",
    "TargetBackend",
]
