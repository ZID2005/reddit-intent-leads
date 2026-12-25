"""Canonical observation contract, state machine, and fingerprinting helpers.

Phase 1 separates ingestion from classification so transient LLM/JSON errors
stay retryable (`failed_retryable`) and are never stored as zero-intent
`discussion` records.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class SourceType(str, Enum):
    SYNTHETIC = "synthetic"
    CSV_IMPORT = "csv_import"
    JSON_IMPORT = "json_import"
    INTERVIEW = "interview"
    SURVEY = "survey"
    SUPPORT = "support"
    HACKER_NEWS = "hacker_news"
    STACK_EXCHANGE = "stack_exchange"
    REDDIT = "reddit"
    X = "x"
    LINKEDIN = "linkedin"


class ClassificationStatus(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    SCORED = "scored"
    FAILED_RETRYABLE = "failed_retryable"
    FAILED_TERMINAL = "failed_terminal"
    REVIEWED = "reviewed"


class AccessScope(str, Enum):
    PUBLIC_AUTHORIZED = "public_authorized"
    WORKSPACE = "workspace"
    PRIVATE_IMPORT = "private_import"


class PermissionStatus(str, Enum):
    SYNTHETIC = "synthetic"
    CONSENTED = "consented"
    APPROVED = "approved"
    UNCONFIRMED = "unconfirmed"
    BLOCKED = "blocked"


class ConnectionStatus(str, Enum):
    NEVER_RUN = "never_run"
    OK = "ok"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    BLOCKED = "blocked"
    ERROR = "error"
    STALE = "stale"


PERMITTED_PERMISSION_STATUSES: frozenset[PermissionStatus] = frozenset(
    {
        PermissionStatus.SYNTHETIC,
        PermissionStatus.CONSENTED,
        PermissionStatus.APPROVED,
    }
)

# Explicit state transition graph separating ingestion from classification.
ALLOWED_STATUS_TRANSITIONS: dict[ClassificationStatus, frozenset[ClassificationStatus]] = {
    ClassificationStatus.QUEUED: frozenset(
        {
            ClassificationStatus.PROCESSING,
            ClassificationStatus.FAILED_TERMINAL,
        }
    ),
    ClassificationStatus.PROCESSING: frozenset(
        {
            ClassificationStatus.SCORED,
            ClassificationStatus.FAILED_RETRYABLE,
            ClassificationStatus.FAILED_TERMINAL,
        }
    ),
    ClassificationStatus.FAILED_RETRYABLE: frozenset(
        {
            ClassificationStatus.QUEUED,
            ClassificationStatus.PROCESSING,
            ClassificationStatus.FAILED_TERMINAL,
        }
    ),
    ClassificationStatus.SCORED: frozenset(
        {
            ClassificationStatus.REVIEWED,
            ClassificationStatus.QUEUED,  # explicit rescore with newer model/prompt version
        }
    ),
    ClassificationStatus.FAILED_TERMINAL: frozenset(
        {
            ClassificationStatus.QUEUED,  # manual replay only
        }
    ),
    ClassificationStatus.REVIEWED: frozenset(
        {
            ClassificationStatus.REVIEWED,
            ClassificationStatus.QUEUED,  # explicit rescore
        }
    ),
}

_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_WHITESPACE_RE = re.compile(r"\s+")
_CONTROL_CHARS_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")


class InvalidStatusTransitionError(ValueError):
    """Raised when an invalid classification status transition is requested."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_text_for_fingerprint(title: str | None, body: str) -> str:
    """Normalize title + body so cosmetic differences still match as copies."""
    combined = f"{title or ''} {body or ''}".lower()
    cleaned = _NON_ALNUM_RE.sub(" ", combined)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def compute_content_fingerprint(title: str | None, body: str) -> str:
    """Return a deterministic SHA-256 hex fingerprint of normalized text."""
    normalized = normalize_text_for_fingerprint(title, body)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def sanitize_error_message(message: str | None, max_len: int = 240) -> str | None:
    """Strip control characters and truncate error text so logs never store blobs."""
    if not message:
        return None
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(message)).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned or None


def compute_retry_backoff_seconds(
    attempt_count: int,
    base_seconds: int = 30,
    cap_seconds: int = 3600,
) -> int:
    """Capped exponential backoff in seconds (30s, 60s, 120s, ... <= 3600s)."""
    safe_attempt = max(1, int(attempt_count))
    return min(cap_seconds, base_seconds * (2 ** (safe_attempt - 1)))


def validate_status_transition(
    current: ClassificationStatus,
    target: ClassificationStatus,
) -> None:
    """Raise InvalidStatusTransitionError if `current -> target` is disallowed."""
    allowed = ALLOWED_STATUS_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise InvalidStatusTransitionError(
            f"Cannot transition observation status from '{current.value}' to '{target.value}'."
        )


class CanonicalObservation(BaseModel):
    """Normalized observation stored in `public.source_observations`."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    workspace_id: str = Field(default="default", min_length=1, max_length=128)
    project_id: str = Field(default="default", min_length=1, max_length=128)
    source_type: SourceType
    external_id: str = Field(min_length=1, max_length=256)
    source_url_or_ref: str | None = Field(default=None, max_length=1024)
    title: str | None = Field(default=None, max_length=500)
    body: str = Field(min_length=1, max_length=20000)
    language: str = Field(default="en", min_length=2, max_length=16)
    published_at: datetime | None = None
    retrieved_at: datetime = Field(default_factory=utc_now)
    content_fingerprint: str = ""
    is_duplicate_content: bool = False
    duplicate_of_id: str | None = None
    retention_policy: str = Field(default="standard_90d", min_length=1, max_length=64)
    expires_at: datetime | None = None
    access_scope: AccessScope = AccessScope.WORKSPACE
    classification_status: ClassificationStatus = ClassificationStatus.QUEUED
    attempt_count: int = Field(default=0, ge=0)
    next_retry_at: datetime | None = None
    last_error: str | None = None
    raw_metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("language")
    @classmethod
    def _normalize_language(cls, value: str) -> str:
        return value.lower().strip() or "en"

    @field_validator("last_error", mode="before")
    @classmethod
    def _clean_error(cls, value: Any) -> str | None:
        return sanitize_error_message(value) if value is not None else None

    @model_validator(mode="after")
    def _ensure_fingerprint(self) -> CanonicalObservation:
        if not self.content_fingerprint:
            self.content_fingerprint = compute_content_fingerprint(self.title, self.body)
        return self

    @property
    def canonical_key(self) -> tuple[str, str, str]:
        return (self.workspace_id, self.source_type.value, self.external_id)

    def to_db_row(self, include_id: bool = True) -> dict[str, Any]:
        """Serialize to a JSON-safe dict matching `public.source_observations`."""
        row: dict[str, Any] = {
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "source_type": self.source_type.value,
            "external_id": self.external_id,
            "source_url_or_ref": self.source_url_or_ref,
            "title": self.title,
            "body": self.body,
            "language": self.language,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "retrieved_at": self.retrieved_at.isoformat(),
            "content_fingerprint": self.content_fingerprint,
            "is_duplicate_content": self.is_duplicate_content,
            "duplicate_of_id": self.duplicate_of_id,
            "retention_policy": self.retention_policy,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "access_scope": self.access_scope.value,
            "classification_status": self.classification_status.value,
            "attempt_count": self.attempt_count,
            "next_retry_at": self.next_retry_at.isoformat() if self.next_retry_at else None,
            "last_error": self.last_error,
            "raw_metadata": self.raw_metadata,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }
        if include_id:
            row["id"] = self.id
        return row


class SourceConnectionState(BaseModel):
    """Persisted checkpoint, permission, and rate-limit state for one source."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    workspace_id: str = Field(default="default", min_length=1, max_length=128)
    project_id: str = Field(default="default", min_length=1, max_length=128)
    source_type: SourceType
    connection_name: str = Field(min_length=1, max_length=128)
    enabled: bool = False
    permission_status: PermissionStatus = PermissionStatus.UNCONFIRMED
    cursor: str | None = None
    last_successful_run_at: datetime | None = None
    last_status: ConnectionStatus = ConnectionStatus.NEVER_RUN
    last_error: str | None = None
    rate_limit_remaining: int | None = None
    backoff_until: datetime | None = None
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("last_error", mode="before")
    @classmethod
    def _clean_error(cls, value: Any) -> str | None:
        return sanitize_error_message(value) if value is not None else None

    def to_db_row(self, include_id: bool = True) -> dict[str, Any]:
        row: dict[str, Any] = {
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "source_type": self.source_type.value,
            "connection_name": self.connection_name,
            "enabled": self.enabled,
            "permission_status": self.permission_status.value,
            "cursor": self.cursor,
            "last_successful_run_at": (
                self.last_successful_run_at.isoformat()
                if self.last_successful_run_at
                else None
            ),
            "last_status": self.last_status.value,
            "last_error": self.last_error,
            "rate_limit_remaining": self.rate_limit_remaining,
            "backoff_until": self.backoff_until.isoformat() if self.backoff_until else None,
            "updated_at": self.updated_at.isoformat(),
        }
        if include_id:
            row["id"] = self.id
        return row


class IngestionReport(BaseModel):
    """Structured summary produced by every replayable ingestion run."""

    source_type: str
    connection_name: str
    fetched: int = 0
    inserted: int = 0
    exact_duplicates: int = 0
    fingerprint_matches: int = 0
    rejected: int = 0
    queued: int = 0
    next_cursor: str | None = None
    errors: list[str] = Field(default_factory=list)
