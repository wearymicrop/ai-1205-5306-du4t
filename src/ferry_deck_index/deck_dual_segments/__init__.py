"""Dual-mode inverted and numeric range segment index for ferry vehicle decks."""

from .contracts import DeckPostingEntry, DualSegmentSnapshot, NumericIndexStats, SegmentBuildReport
from .service import DeckDualSegmentsService

__all__ = [
    "DeckDualSegmentsService",
    "DeckPostingEntry",
    "DualSegmentSnapshot",
    "NumericIndexStats",
    "SegmentBuildReport",
]
