"""Dual-mode Ro-Ro crossing query executor with RRF/IPS debiasing and batch invariance."""

from .contracts import CrossingQuery, CrossingSearchResult, DualRecallCandidate
from .service import CrossingQueryExecService

__all__ = [
    "CrossingQuery",
    "CrossingQueryExecService",
    "CrossingSearchResult",
    "DualRecallCandidate",
]
