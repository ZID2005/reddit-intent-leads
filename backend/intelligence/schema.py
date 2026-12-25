"""Pydantic v2 contracts for versioned multi-dimension scoring & evidence spans."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.sources.schema import sanitize_error_message, utc_now


class SignalCategoryV2(str, Enum):
    BUYING_INTENT = "buying_intent"
    PAIN_POINT = "pain_point"
    COMPARISON = "comparison"
    COMPETITOR_GAP = "competitor_gap"
    COUNTEREXAMPLE = "counterexample"
    RESEARCH = "research"
    DISCUSSION = "discussion"
    UNKNOWN = "unknown"


class EvidenceQuality(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class EvidenceDimension(str, Enum):
    RELEVANCE = "relevance"
    PAIN_SEVERITY = "pain_severity"
    URGENCY = "urgency"
    PURCHASE_INTENT = "purchase_intent"
    COUNTEREVIDENCE = "counterevidence"
    ALTERNATIVE = "alternative"


class AnalysisRunStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"
    BUDGET_STOPPED = "budget_stopped"
    FAILED = "failed"


class ScoringError(Exception):
    """Base exception for Phase 2 classification errors."""


class RetryableScoringError(ScoringError):
    """Transient failure (429, 5xx, network timeout, invalid JSON/schema)."""

    def __init__(self, message: str, *, retry_after_seconds: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class TerminalScoringError(ScoringError):
    """Permanent failure (400/401/403/404 or invalid request payload)."""


class BudgetExceededError(ScoringError):
    """Raised/returned when a batch hits its configured item or token budget."""


def build_source_text(title: str | None, body: str) -> str:
    """Canonical combined text used for verbatim evidence-span verification."""
    clean_title = (title or "").strip()
    clean_body = (body or "").strip()
    if clean_title and clean_body:
        return f"{clean_title}\n{clean_body}"
    return clean_title or clean_body


def locate_verbatim_span(source_text: str, quote: str) -> tuple[int, int] | None:
    """Locate *quote* inside *source_text* (exact first, then case-insensitive).

    Returns (char_start, char_end) if grounded verbatim, else None.
    """
    q = (quote or "").strip()
    if not q or not source_text:
        return None
    idx = source_text.find(q)
    if idx != -1:
        return (idx, idx + len(q))
    idx_lower = source_text.lower().find(q.lower())
    if idx_lower != -1:
        return (idx_lower, idx_lower + len(q))
    return None


class DimensionAssessment(BaseModel):
    """One scoring dimension; score must be null when supporting text is absent."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    score: int | None = Field(default=None, ge=0, le=100)
    evidence_quote: str | None = Field(default=None, max_length=600)
    rationale: str = Field(default="", max_length=400)


class RawLLMScoringPayload(BaseModel):
    """Strict typed JSON schema expected from the LLM classifier."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    primary_category: SignalCategoryV2
    relevance: DimensionAssessment
    pain_severity: DimensionAssessment
    urgency: DimensionAssessment
    purchase_intent: DimensionAssessment
    evidence_quality: EvidenceQuality
    confidence: float = Field(ge=0.0, le=1.0)
    is_counterevidence: bool = False
    counterevidence_quote: str | None = Field(default=None, max_length=600)
    mentioned_alternatives: list[str] = Field(default_factory=list)
    rationale: str = Field(min_length=1, max_length=800)
    uncertainty_notes: str | None = Field(default=None, max_length=500)

    @field_validator("confidence", mode="before")
    @classmethod
    def _normalize_confidence(cls, value: Any) -> float:
        num = float(value)
        if 1.0 < num <= 100.0:
            num = num / 100.0
        return round(num, 4)

    @field_validator("mentioned_alternatives", mode="before")
    @classmethod
    def _clean_alternatives(cls, value: Any) -> list[str]:
        if not value:
            return []
        if not isinstance(value, list):
            return [str(value).strip()] if str(value).strip() else []
        seen: set[str] = set()
        out: list[str] = []
        for item in value:
            cleaned = str(item).strip()
            key = cleaned.lower()
            if cleaned and key not in seen:
                seen.add(key)
                out.append(cleaned[:80])
        return out[:15]


class EvidenceRef(BaseModel):
    """Verbatim quote reference linked to a signal score and observation."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    signal_score_id: str
    observation_id: str
    workspace_id: str = "default"
    dimension: EvidenceDimension
    quote_text: str = Field(min_length=1, max_length=600)
    char_start: int | None = Field(default=None, ge=0)
    char_end: int | None = Field(default=None, ge=0)
    verified_substring: bool = False
    created_at: datetime = Field(default_factory=utc_now)

    def to_db_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "signal_score_id": self.signal_score_id,
            "observation_id": self.observation_id,
            "workspace_id": self.workspace_id,
            "dimension": self.dimension.value,
            "quote_text": self.quote_text,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "verified_substring": self.verified_substring,
            "created_at": self.created_at.isoformat(),
        }


class SignalScoreRecord(BaseModel):
    """Versioned score row matching `public.signal_scores`."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    observation_id: str
    analysis_run_id: str | None = None
    workspace_id: str = "default"
    model_name: str
    prompt_version: str
    primary_category: SignalCategoryV2
    relevance_score: int | None = Field(default=None, ge=0, le=100)
    pain_severity_score: int | None = Field(default=None, ge=0, le=100)
    urgency_score: int | None = Field(default=None, ge=0, le=100)
    purchase_intent_score: int | None = Field(default=None, ge=0, le=100)
    evidence_quality: EvidenceQuality
    confidence: float = Field(ge=0.0, le=1.0)
    is_counterevidence: bool = False
    mentioned_alternatives: list[str] = Field(default_factory=list)
    rationale: str = Field(min_length=1, max_length=800)
    uncertainty_notes: str | None = Field(default=None, max_length=500)
    ungrounded_count: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=utc_now)

    def to_db_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "observation_id": self.observation_id,
            "analysis_run_id": self.analysis_run_id,
            "workspace_id": self.workspace_id,
            "model_name": self.model_name,
            "prompt_version": self.prompt_version,
            "primary_category": self.primary_category.value,
            "relevance_score": self.relevance_score,
            "pain_severity_score": self.pain_severity_score,
            "urgency_score": self.urgency_score,
            "purchase_intent_score": self.purchase_intent_score,
            "evidence_quality": self.evidence_quality.value,
            "confidence": self.confidence,
            "is_counterevidence": self.is_counterevidence,
            "mentioned_alternatives": self.mentioned_alternatives,
            "rationale": self.rationale,
            "uncertainty_notes": self.uncertainty_notes,
            "ungrounded_count": self.ungrounded_count,
            "created_at": self.created_at.isoformat(),
        }


class AnalysisRunRecord(BaseModel):
    """Batch run record matching `public.analysis_runs`."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    workspace_id: str = "default"
    project_id: str = "default"
    model_name: str
    prompt_version: str
    target_segment: str
    target_question: str
    status: AnalysisRunStatus = AnalysisRunStatus.RUNNING
    claimed_count: int = Field(default=0, ge=0)
    scored_count: int = Field(default=0, ge=0)
    failed_retryable_count: int = Field(default=0, ge=0)
    failed_terminal_count: int = Field(default=0, ge=0)
    ungrounded_spans_dropped: int = Field(default=0, ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    error_summary: str | None = None
    started_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None

    @field_validator("error_summary", mode="before")
    @classmethod
    def _clean_summary(cls, value: Any) -> str | None:
        return sanitize_error_message(value) if value is not None else None

    def to_db_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "model_name": self.model_name,
            "prompt_version": self.prompt_version,
            "target_segment": self.target_segment,
            "target_question": self.target_question,
            "status": self.status.value,
            "claimed_count": self.claimed_count,
            "scored_count": self.scored_count,
            "failed_retryable_count": self.failed_retryable_count,
            "failed_terminal_count": self.failed_terminal_count,
            "ungrounded_spans_dropped": self.ungrounded_spans_dropped,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "error_summary": self.error_summary,
            "started_at": self.started_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }
