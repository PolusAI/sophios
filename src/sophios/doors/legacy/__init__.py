"""Quarantined 0.0.1 legacy door (`steps:`/`wic:` parser, edge inference, anchor linking)."""
from .infer import InferencePolicy
from .parse import peek_wic_dialect
from .wire import load_legacy_wic

__all__ = [
    "InferencePolicy",
    "load_legacy_wic",
    "peek_wic_dialect",
]
