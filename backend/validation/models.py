"""Pydantic v2 models for the validation workspace and actionable feedback."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from backend.sources.schema import utc_now


class TestType(str, Enum):
    INTERVIEW = "interview"
    LANDING_PAGE = "landing_page"
    CONCIERGE = "concierge"
    PILOT = "pilot"
    PRICING_TEST = "pricing_test"
    SURVEY = "survey"


class BuyerCommitment(str, Enum):
    NONE = "none"
    INTEREST = "interest"
    MEETING_BOOKED = "meeting_booked"
    LETTER_OF_INTENT = "letter_of_intent"
    PAID_PILOT = "paid_pilot"


class TestConfidence(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class DecisionState(str, Enum):
    EXPLORING = "exploring"
    GO = "go"
    ITERATE = "iterate"
    NO_GO = "no_go"
    PARKED = "parked"


class UserFeedbackTarget(str, Enum):
    OBSERVATION = "observation"
    CLUSTER = "cluster"
    ALERT = "alert"


class FeedbackAction(str, Enum):
    SAVE = "save"
    DISMISS = "dismiss"
    HELPFUL = "helpful"
    NOT_RELEVANT = "not_relevant"
    DUPLICATE = "duplicate"


class ValidationTestRecord(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    workspace_id: str = "default"
    project_id: str = "default"
    cluster_id: str | None = None
    hypothesis: str = Field(min_length=3, max_length=600)
    test_type: TestType = TestType.INTERVIEW
    interview_notes: str = Field(default="", max_length=4000)
    buyer_commitment: BuyerCommitment = BuyerCommitment.NONE
    next_test: str | None = Field(default=None, max_length=400)
    confidence: TestConfidence = TestConfidence.LOW
    decision: DecisionState = DecisionState.EXPLORING
    decision_history: list[dict[str, Any]] = Field(default_factory=list)
    consent_confirmed: bool = True
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    def to_db_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "cluster_id": self.cluster_id,
            "hypothesis": self.hypothesis,
            "test_type": self.test_type.value,
            "interview_notes": self.interview_notes,
            "buyer_commitment": self.buyer_commitment.value,
            "next_test": self.next_test,
            "confidence": self.confidence.value,
            "decision": self.decision.value,
            "decision_history": self.decision_history,
            "consent_confirmed": self.consent_confirmed,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class FeedbackRecord(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    workspace_id: str = "default"
    user_id: str = Field(min_length=1, max_length=128)
    target_type: UserFeedbackTarget
    target_id: str = Field(min_length=1, max_length=128)
    action: FeedbackAction
    note: str | None = Field(default=None, max_length=500)
    idempotency_key: str | None = Field(default=None, max_length=160)
    created_at: datetime = Field(default_factory=utc_now)

    def to_db_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "user_id": self.user_id,
            "target_type": self.target_type.value,
            "target_id": self.target_id,
            "action": self.action.value,
            "note": self.note,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at.isoformat(),
        }
