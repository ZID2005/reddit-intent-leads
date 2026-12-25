"""Versioned score & evidence stores (InMemory for tests, Supabase for live)."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any

from backend.intelligence.schema import (
    AnalysisRunRecord,
    EvidenceRef,
    SignalScoreRecord,
)

logger = logging.getLogger(__name__)

ANALYSIS_RUNS_TABLE = "analysis_runs"
SIGNAL_SCORES_TABLE = "signal_scores"
EVIDENCE_REFS_TABLE = "evidence_refs"


class ScoreStore(ABC):
    """Storage contract preserving versioned scores and grounded evidence refs."""

    @abstractmethod
    def create_run(self, run: AnalysisRunRecord) -> AnalysisRunRecord:
        """Persist a new analysis_runs record."""

    @abstractmethod
    def update_run(self, run: AnalysisRunRecord) -> AnalysisRunRecord:
        """Persist final or intermediate metrics on an analysis_runs record."""

    @abstractmethod
    def save_score_with_evidence(
        self,
        score: SignalScoreRecord,
        evidence_refs: list[EvidenceRef],
    ) -> tuple[SignalScoreRecord, bool]:
        """Save a versioned score + evidence refs without overwriting prior versions.

        Returns:
            (stored_score, created_new) — created_new=False if exact
            (observation_id, model_name, prompt_version) already existed.
        """

    @abstractmethod
    def list_scores_for_observation(self, observation_id: str) -> list[SignalScoreRecord]:
        """Return all versioned scores for one observation."""

    @abstractmethod
    def list_evidence_for_score(self, signal_score_id: str) -> list[EvidenceRef]:
        """Return grounded evidence refs for one score version."""


class InMemoryScoreStore(ScoreStore):
    """Offline store for unit tests and local evaluation runs."""

    def __init__(self) -> None:
        self._runs: dict[str, AnalysisRunRecord] = {}
        self._scores: dict[str, SignalScoreRecord] = {}
        self._score_id_by_version: dict[tuple[str, str, str], str] = {}
        self._evidence_by_score: dict[str, list[EvidenceRef]] = {}

    def create_run(self, run: AnalysisRunRecord) -> AnalysisRunRecord:
        copy = run.model_copy(deep=True)
        self._runs[copy.id] = copy
        return copy.model_copy(deep=True)

    def update_run(self, run: AnalysisRunRecord) -> AnalysisRunRecord:
        copy = run.model_copy(deep=True)
        self._runs[copy.id] = copy
        return copy.model_copy(deep=True)

    def get_run(self, run_id: str) -> AnalysisRunRecord | None:
        run = self._runs.get(run_id)
        return run.model_copy(deep=True) if run else None

    def save_score_with_evidence(
        self,
        score: SignalScoreRecord,
        evidence_refs: list[EvidenceRef],
    ) -> tuple[SignalScoreRecord, bool]:
        version_key = (score.observation_id, score.model_name, score.prompt_version)
        existing_id = self._score_id_by_version.get(version_key)
        if existing_id is not None:
            return self._scores[existing_id].model_copy(deep=True), False

        copy = score.model_copy(deep=True)
        self._scores[copy.id] = copy
        self._score_id_by_version[version_key] = copy.id
        self._evidence_by_score[copy.id] = [r.model_copy(deep=True) for r in evidence_refs]
        return copy.model_copy(deep=True), True

    def list_scores_for_observation(self, observation_id: str) -> list[SignalScoreRecord]:
        return [
            s.model_copy(deep=True)
            for s in self._scores.values()
            if s.observation_id == observation_id
        ]

    def list_evidence_for_score(self, signal_score_id: str) -> list[EvidenceRef]:
        return [r.model_copy(deep=True) for r in self._evidence_by_score.get(signal_score_id, [])]


class SupabaseScoreStore(ScoreStore):
    """Supabase-backed store for `analysis_runs`, `signal_scores`, and `evidence_refs`."""

    def __init__(self, client: Any | None = None) -> None:
        if client is not None:
            self._client = client
            return
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL

        if not SUPABASE_URL or not SUPABASE_KEY:
            raise ValueError("SUPABASE_URL and SUPABASE_KEY are required for SupabaseScoreStore.")
        self._client = create_client(SUPABASE_URL, SUPABASE_KEY)

    def create_run(self, run: AnalysisRunRecord) -> AnalysisRunRecord:
        resp = self._client.table(ANALYSIS_RUNS_TABLE).insert(run.to_db_row()).execute()
        if resp.data:
            return AnalysisRunRecord.model_validate(resp.data[0])
        return run.model_copy(deep=True)

    def update_run(self, run: AnalysisRunRecord) -> AnalysisRunRecord:
        payload = run.to_db_row()
        run_id = payload.pop("id")
        resp = (
            self._client.table(ANALYSIS_RUNS_TABLE)
            .update(payload)
            .eq("id", run_id)
            .execute()
        )
        if resp.data:
            return AnalysisRunRecord.model_validate(resp.data[0])
        return run.model_copy(deep=True)

    def save_score_with_evidence(
        self,
        score: SignalScoreRecord,
        evidence_refs: list[EvidenceRef],
    ) -> tuple[SignalScoreRecord, bool]:
        try:
            resp = self._client.table(SIGNAL_SCORES_TABLE).insert(score.to_db_row()).execute()
        except Exception as exc:
            msg = str(exc)
            if "23505" in msg or "duplicate key" in msg.lower():
                existing = (
                    self._client.table(SIGNAL_SCORES_TABLE)
                    .select("*")
                    .eq("observation_id", score.observation_id)
                    .eq("model_name", score.model_name)
                    .eq("prompt_version", score.prompt_version)
                    .limit(1)
                    .execute()
                )
                if existing.data:
                    return SignalScoreRecord.model_validate(existing.data[0]), False
                return score.model_copy(deep=True), False
            raise

        stored_score = (
            SignalScoreRecord.model_validate(resp.data[0])
            if resp.data
            else score.model_copy(deep=True)
        )
        if evidence_refs:
            rows = []
            for ref in evidence_refs:
                row = ref.to_db_row()
                row["signal_score_id"] = stored_score.id
                rows.append(row)
            self._client.table(EVIDENCE_REFS_TABLE).insert(rows).execute()
        return stored_score, True

    def list_scores_for_observation(self, observation_id: str) -> list[SignalScoreRecord]:
        resp = (
            self._client.table(SIGNAL_SCORES_TABLE)
            .select("*")
            .eq("observation_id", observation_id)
            .order("created_at", desc=False)
            .execute()
        )
        return [SignalScoreRecord.model_validate(row) for row in (resp.data or [])]

    def list_evidence_for_score(self, signal_score_id: str) -> list[EvidenceRef]:
        resp = (
            self._client.table(EVIDENCE_REFS_TABLE)
            .select("*")
            .eq("signal_score_id", signal_score_id)
            .execute()
        )
        return [EvidenceRef.model_validate(row) for row in (resp.data or [])]
