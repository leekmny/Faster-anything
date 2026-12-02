"""Native target backends and capability negotiation."""

from .languages import native_declaration
from .native import CppBackend, GoBackend, native_registry, prepare_native
from .registry import BackendCapability, BackendRegistry, TargetBackend
from .rust import PreparedCandidate, RustBackend
from .signature import RustSignature

__all__ = [
    "BackendCapability", "BackendRegistry", "PreparedCandidate", "RustBackend", "RustSignature",
    "CppBackend", "GoBackend", "TargetBackend", "native_declaration", "native_registry", "prepare_native",
]
