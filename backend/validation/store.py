"""Validation test & feedback stores (InMemory for tests, Supabase for live)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from backend.sources.schema import utc_now
from backend.validation.models import (
    BuyerCommitment,
    DecisionState,
    FeedbackRecord,
    TestConfidence,
    ValidationTestRecord,
)

TESTS_TABLE = "validation_tests"
FEEDBACK_TABLE = "user_feedback"


class ValidationStore(ABC):
    @abstractmethod
    def create_test(self, record: ValidationTestRecord) -> ValidationTestRecord:
        ...

    @abstractmethod
    def list_tests(
        self,
        *,
        workspace_id: str = "default",
        project_id: str = "default",
    ) -> list[ValidationTestRecord]:
        ...

    @abstractmethod
    def get_test(self, test_id: str) -> ValidationTestRecord | None:
        ...

    @abstractmethod
    def record_decision(
        self,
        test_id: str,
        *,
        decision: DecisionState,
        confidence: TestConfidence | None = None,
        buyer_commitment: BuyerCommitment | None = None,
        interview_notes: str | None = None,
        next_test: str | None = None,
        rationale: str = "",
        now: datetime | None = None,
    ) -> ValidationTestRecord:
        ...

    @abstractmethod
    def record_feedback(self, feedback: FeedbackRecord) -> tuple[FeedbackRecord, bool]:
        """Persist feedback idempotently; returns (record, created_new)."""

    @abstractmethod
    def list_feedback(self, *, workspace_id: str = "default") -> list[FeedbackRecord]:
        ...


def _apply_decision_update(
    current: ValidationTestRecord,
    *,
    decision: DecisionState,
    confidence: TestConfidence | None,
    buyer_commitment: BuyerCommitment | None,
    interview_notes: str | None,
    next_test: str | None,
    rationale: str,
    now: datetime,
) -> ValidationTestRecord:
    updated = current.model_copy(deep=True)
    updated.decision = decision
    if confidence is not None:
        updated.confidence = confidence
    if buyer_commitment is not None:
        updated.buyer_commitment = buyer_commitment
    if interview_notes is not None:
        updated.interview_notes = interview_notes
    if next_test is not None:
        updated.next_test = next_test
    updated.updated_at = now
    entry = {
        "decision": decision.value,
        "confidence": updated.confidence.value,
        "buyer_commitment": updated.buyer_commitment.value,
        "rationale": rationale.strip(),
        "at": now.isoformat(),
    }
    updated.decision_history = (list(updated.decision_history) + [entry])[-50:]
    return updated


class InMemoryValidationStore(ValidationStore):
    def __init__(self) -> None:
        self._tests: dict[str, ValidationTestRecord] = {}
        self._feedback: dict[str, FeedbackRecord] = {}
        self._feedback_by_key: dict[str, str] = {}

    def create_test(self, record: ValidationTestRecord) -> ValidationTestRecord:
        if not record.consent_confirmed:
            raise ValueError("Consent confirmation is required before storing interview notes.")
        copy = record.model_copy(deep=True)
        if not copy.decision_history:
            copy.decision_history = [
                {
                    "decision": copy.decision.value,
                    "confidence": copy.confidence.value,
                    "buyer_commitment": copy.buyer_commitment.value,
                    "rationale": "Initial hypothesis created.",
                    "at": copy.created_at.isoformat(),
                }
            ]
        self._tests[copy.id] = copy
        return copy.model_copy(deep=True)

    def list_tests(
        self,
        *,
        workspace_id: str = "default",
        project_id: str = "default",
    ) -> list[ValidationTestRecord]:
        items = [
            t.model_copy(deep=True)
            for t in self._tests.values()
            if t.workspace_id == workspace_id and t.project_id == project_id
        ]
        items.sort(key=lambda t: t.updated_at, reverse=True)
        return items

    def get_test(self, test_id: str) -> ValidationTestRecord | None:
        t = self._tests.get(test_id)
        return t.model_copy(deep=True) if t else None

    def record_decision(
        self,
        test_id: str,
        *,
        decision: DecisionState,
        confidence: TestConfidence | None = None,
        buyer_commitment: BuyerCommitment | None = None,
        interview_notes: str | None = None,
        next_test: str | None = None,
        rationale: str = "",
        now: datetime | None = None,
    ) -> ValidationTestRecord:
        current = self._tests.get(test_id)
        if current is None:
            raise KeyError(f"Validation test not found: {test_id}")
        updated = _apply_decision_update(
            current,
            decision=decision,
            confidence=confidence,
            buyer_commitment=buyer_commitment,
            interview_notes=interview_notes,
            next_test=next_test,
            rationale=rationale,
            now=now or utc_now(),
        )
        self._tests[test_id] = updated
        return updated.model_copy(deep=True)

    def record_feedback(self, feedback: FeedbackRecord) -> tuple[FeedbackRecord, bool]:
        if feedback.idempotency_key and feedback.idempotency_key in self._feedback_by_key:
            existing = self._feedback[self._feedback_by_key[feedback.idempotency_key]]
            return existing.model_copy(deep=True), False
        copy = feedback.model_copy(deep=True)
        self._feedback[copy.id] = copy
        if copy.idempotency_key:
            self._feedback_by_key[copy.idempotency_key] = copy.id
        return copy.model_copy(deep=True), True

    def list_feedback(self, *, workspace_id: str = "default") -> list[FeedbackRecord]:
        return [
            f.model_copy(deep=True)
            for f in self._feedback.values()
            if f.workspace_id == workspace_id
        ]


class SupabaseValidationStore(ValidationStore):
    def __init__(self, client: Any | None = None) -> None:
        if client is not None:
            self._client = client
            return
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL

        if not SUPABASE_URL or not SUPABASE_KEY:
            raise ValueError("SUPABASE_URL and SUPABASE_KEY are required.")
        self._client = create_client(SUPABASE_URL, SUPABASE_KEY)

    def create_test(self, record: ValidationTestRecord) -> ValidationTestRecord:
        if not record.consent_confirmed:
            raise ValueError("Consent confirmation is required before storing interview notes.")
        copy = record.model_copy(deep=True)
        if not copy.decision_history:
            copy.decision_history = [
                {
                    "decision": copy.decision.value,
                    "confidence": copy.confidence.value,
                    "buyer_commitment": copy.buyer_commitment.value,
                    "rationale": "Initial hypothesis created.",
                    "at": copy.created_at.isoformat(),
                }
            ]
        resp = self._client.table(TESTS_TABLE).insert(copy.to_db_row()).execute()
        return ValidationTestRecord.model_validate(resp.data[0]) if resp.data else copy

    def list_tests(
        self,
        *,
        workspace_id: str = "default",
        project_id: str = "default",
    ) -> list[ValidationTestRecord]:
        resp = (
            self._client.table(TESTS_TABLE)
            .select("*")
            .eq("workspace_id", workspace_id)
            .eq("project_id", project_id)
            .order("updated_at", desc=True)
            .execute()
        )
        return [ValidationTestRecord.model_validate(r) for r in (resp.data or [])]

    def get_test(self, test_id: str) -> ValidationTestRecord | None:
        resp = (
            self._client.table(TESTS_TABLE)
            .select("*")
            .eq("id", test_id)
            .limit(1)
            .execute()
        )
        return ValidationTestRecord.model_validate(resp.data[0]) if resp.data else None

    def record_decision(
        self,
        test_id: str,
        *,
        decision: DecisionState,
        confidence: TestConfidence | None = None,
        buyer_commitment: BuyerCommitment | None = None,
        interview_notes: str | None = None,
        next_test: str | None = None,
        rationale: str = "",
        now: datetime | None = None,
    ) -> ValidationTestRecord:
        current = self.get_test(test_id)
        if current is None:
            raise KeyError(f"Validation test not found: {test_id}")
        updated = _apply_decision_update(
            current,
            decision=decision,
            confidence=confidence,
            buyer_commitment=buyer_commitment,
            interview_notes=interview_notes,
            next_test=next_test,
            rationale=rationale,
            now=now or utc_now(),
        )
        payload = updated.to_db_row()
        payload.pop("id", None)
        resp = self._client.table(TESTS_TABLE).update(payload).eq("id", test_id).execute()
        return ValidationTestRecord.model_validate(resp.data[0]) if resp.data else updated

    def record_feedback(self, feedback: FeedbackRecord) -> tuple[FeedbackRecord, bool]:
        try:
            resp = self._client.table(FEEDBACK_TABLE).insert(feedback.to_db_row()).execute()
            return (
                FeedbackRecord.model_validate(resp.data[0]) if resp.data else feedback,
                True,
            )
        except Exception as exc:
            msg = str(exc)
            if "23505" in msg or "duplicate key" in msg.lower():
                if feedback.idempotency_key:
                    existing = (
                        self._client.table(FEEDBACK_TABLE)
                        .select("*")
                        .eq("idempotency_key", feedback.idempotency_key)
                        .limit(1)
                        .execute()
                    )
                    if existing.data:
                        return FeedbackRecord.model_validate(existing.data[0]), False
                return feedback, False
            raise

    def list_feedback(self, *, workspace_id: str = "default") -> list[FeedbackRecord]:
        resp = (
            self._client.table(FEEDBACK_TABLE)
            .select("*")
            .eq("workspace_id", workspace_id)
            .order("created_at", desc=True)
            .execute()
        )
        return [FeedbackRecord.model_validate(r) for r in (resp.data or [])]
