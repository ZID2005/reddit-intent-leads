"""SignalRadar 2.0 source ingestion package (Phase 1)."""

from backend.sources.schema import (
    ALLOWED_STATUS_TRANSITIONS,
    AccessScope,
    CanonicalObservation,
    ClassificationStatus,
    ConnectionStatus,
    IngestionReport,
    InvalidStatusTransitionError,
    PermissionStatus,
    SourceConnectionState,
    SourceType,
    compute_content_fingerprint,
    compute_retry_backoff_seconds,
    normalize_text_for_fingerprint,
    sanitize_error_message,
)
from backend.sources.base import PolicyBlockedError, SourceAdapter
from backend.sources.fixture_adapter import FixtureAdapter
from backend.sources.hn_adapter import HackerNewsAdapter, SourceFetchError
from backend.sources.stackexchange_adapter import StackExchangeAdapter
from backend.sources.observation_store import (
    InMemoryObservationStore,
    ObservationStore,
    SupabaseObservationStore,
)

__all__ = [
    "ALLOWED_STATUS_TRANSITIONS",
    "AccessScope",
    "CanonicalObservation",
    "ClassificationStatus",
    "ConnectionStatus",
    "FixtureAdapter",
    "HackerNewsAdapter",
    "InMemoryObservationStore",
    "IngestionReport",
    "InvalidStatusTransitionError",
    "ObservationStore",
    "PermissionStatus",
    "PolicyBlockedError",
    "SourceAdapter",
    "SourceConnectionState",
    "SourceFetchError",
    "SourceType",
    "StackExchangeAdapter",
    "SupabaseObservationStore",
    "compute_content_fingerprint",
    "compute_retry_backoff_seconds",
    "normalize_text_for_fingerprint",
    "sanitize_error_message",
]
