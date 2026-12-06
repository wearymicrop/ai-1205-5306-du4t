"""Incremental Ro-Ro ferry deck delta feeder with sequence and window guards."""

from .contracts import DeckSlotDelta, IngestBatchResult, RejectedDelta
from .service import VoyageDeltaFeederService

__all__ = [
    "DeckSlotDelta",
    "IngestBatchResult",
    "RejectedDelta",
    "VoyageDeltaFeederService",
]
