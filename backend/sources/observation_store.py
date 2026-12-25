"""Observation & connection stores (InMemory for offline tests, Supabase for live)."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import Any

from backend.sources.schema import (
    CanonicalObservation,
    ClassificationStatus,
    IngestionReport,
    SourceConnectionState,
    compute_retry_backoff_seconds,
    sanitize_error_message,
    utc_now,
    validate_status_transition,
)

logger = logging.getLogger(__name__)

OBSERVATIONS_TABLE = "source_observations"
CONNECTIONS_TABLE = "source_connections"


class ObservationStore(ABC):
    """Storage contract shared by InMemory and Supabase implementations."""

    @abstractmethod
    def ingest_observations(
        self,
        observations: list[CanonicalObservation],
        *,
        source_type: str = "synthetic",
        connection_name: str = "manual",
        next_cursor: str | None = None,
        initial_errors: list[str] | None = None,
    ) -> IngestionReport:
        """Persist observations idempotently with canonical + fingerprint dedupe."""

    @abstractmethod
    def get_by_id(self, obs_id: str) -> CanonicalObservation | None:
        """Fetch a single observation by primary ID."""

    @abstractmethod
    def list_claimable_for_classification(
        self,
        *,
        workspace_id: str = "default",
        limit: int = 25,
        now: datetime | None = None,
    ) -> list[CanonicalObservation]:
        """Return queued observations and retry-due failed_retryable observations."""

    @abstractmethod
    def transition_status(
        self,
        obs_id: str,
        to_status: ClassificationStatus,
        *,
        error_message: str | None = None,
        max_attempts: int = 3,
        base_backoff_seconds: int = 30,
        now: datetime | None = None,
    ) -> CanonicalObservation:
        """Transition classification state with validation, attempts, and backoff."""

    @abstractmethod
    def delete_expired(self, *, now: datetime | None = None) -> int:
        """Delete observations whose `expires_at <= now`. Returns deleted count."""

    @abstractmethod
    def upsert_connection_state(self, state: SourceConnectionState) -> SourceConnectionState:
        """Persist source cursor, permission, and rate-limit state."""

    @abstractmethod
    def get_connection_state(
        self,
        *,
        workspace_id: str,
        project_id: str,
        source_type: str,
        connection_name: str,
    ) -> SourceConnectionState | None:
        """Fetch persisted source connection state."""


def _compute_transition_fields(
    current: CanonicalObservation,
    requested_status: ClassificationStatus,
    *,
    error_message: str | None,
    max_attempts: int,
    base_backoff_seconds: int,
    now: datetime,
) -> tuple[ClassificationStatus, int, datetime | None, str | None]:
    """Validate transition and calculate (status, attempt_count, next_retry_at, last_error)."""
    validate_status_transition(current.classification_status, requested_status)

    attempt_count = current.attempt_count
    next_retry_at: datetime | None = None
    final_status = requested_status
    cleaned_error = sanitize_error_message(error_message)

    if requested_status == ClassificationStatus.PROCESSING:
        attempt_count += 1
        cleaned_error = current.last_error
    elif requested_status == ClassificationStatus.FAILED_RETRYABLE:
        if attempt_count >= max_attempts:
            final_status = ClassificationStatus.FAILED_TERMINAL
            next_retry_at = None
        else:
            delay = compute_retry_backoff_seconds(
                attempt_count,
                base_seconds=base_backoff_seconds,
            )
            next_retry_at = now + timedelta(seconds=delay)
    elif requested_status == ClassificationStatus.FAILED_TERMINAL:
        next_retry_at = None
    elif requested_status == ClassificationStatus.QUEUED:
        # Manual replay or explicit rescore resets scheduling cleanly.
        next_retry_at = None
        if current.classification_status in (
            ClassificationStatus.FAILED_TERMINAL,
            ClassificationStatus.SCORED,
            ClassificationStatus.REVIEWED,
        ):
            attempt_count = 0
            cleaned_error = None
    elif requested_status in (ClassificationStatus.SCORED, ClassificationStatus.REVIEWED):
        next_retry_at = None
        cleaned_error = None

    return final_status, attempt_count, next_retry_at, cleaned_error


class InMemoryObservationStore(ObservationStore):
    """Offline store for unit tests and dry-run fixture imports."""

    def __init__(self) -> None:
        self._by_id: dict[str, CanonicalObservation] = {}
        self._id_by_canonical: dict[tuple[str, str, str], str] = {}
        self._first_id_by_fingerprint: dict[tuple[str, str], str] = {}
        self._connections: dict[tuple[str, str, str, str], SourceConnectionState] = {}

    def ingest_observations(
        self,
        observations: list[CanonicalObservation],
        *,
        source_type: str = "synthetic",
        connection_name: str = "manual",
        next_cursor: str | None = None,
        initial_errors: list[str] | None = None,
    ) -> IngestionReport:
        errors = list(initial_errors or [])
        report = IngestionReport(
            source_type=source_type,
            connection_name=connection_name,
            fetched=len(observations) + len(errors),
            rejected=len(errors),
            next_cursor=next_cursor,
            errors=errors,
        )

        for obs in observations:
            if obs.canonical_key in self._id_by_canonical:
                report.exact_duplicates += 1
                continue

            stored = obs.model_copy(deep=True)
            fp_key = (stored.workspace_id, stored.content_fingerprint)
            original_id = self._first_id_by_fingerprint.get(fp_key)
            if original_id is not None:
                stored.is_duplicate_content = True
                stored.duplicate_of_id = original_id
                report.fingerprint_matches += 1
            else:
                stored.is_duplicate_content = False
                stored.duplicate_of_id = None
                self._first_id_by_fingerprint[fp_key] = stored.id

            self._by_id[stored.id] = stored
            self._id_by_canonical[stored.canonical_key] = stored.id
            report.inserted += 1
            if stored.classification_status == ClassificationStatus.QUEUED:
                report.queued += 1

        return report

    def get_by_id(self, obs_id: str) -> CanonicalObservation | None:
        obs = self._by_id.get(obs_id)
        return obs.model_copy(deep=True) if obs else None

    def list_claimable_for_classification(
        self,
        *,
        workspace_id: str = "default",
        limit: int = 25,
        now: datetime | None = None,
    ) -> list[CanonicalObservation]:
        ref_time = now or utc_now()
        claimable: list[CanonicalObservation] = []
        for obs in self._by_id.values():
            if obs.workspace_id != workspace_id:
                continue
            if obs.classification_status == ClassificationStatus.QUEUED:
                claimable.append(obs.model_copy(deep=True))
            elif obs.classification_status == ClassificationStatus.FAILED_RETRYABLE:
                if obs.next_retry_at is None or obs.next_retry_at <= ref_time:
                    claimable.append(obs.model_copy(deep=True))

        claimable.sort(key=lambda o: o.created_at)
        return claimable[: max(0, limit)]

    def transition_status(
        self,
        obs_id: str,
        to_status: ClassificationStatus,
        *,
        error_message: str | None = None,
        max_attempts: int = 3,
        base_backoff_seconds: int = 30,
        now: datetime | None = None,
    ) -> CanonicalObservation:
        current = self._by_id.get(obs_id)
        if current is None:
            raise KeyError(f"Observation not found: {obs_id}")

        ref_time = now or utc_now()
        final_status, attempt_count, next_retry_at, last_error = _compute_transition_fields(
            current,
            to_status,
            error_message=error_message,
            max_attempts=max_attempts,
            base_backoff_seconds=base_backoff_seconds,
            now=ref_time,
        )

        current.classification_status = final_status
        current.attempt_count = attempt_count
        current.next_retry_at = next_retry_at
        current.last_error = last_error
        current.updated_at = ref_time
        return current.model_copy(deep=True)

    def delete_expired(self, *, now: datetime | None = None) -> int:
        ref_time = now or utc_now()
        expired_ids = [
            obs_id
            for obs_id, obs in self._by_id.items()
            if obs.expires_at is not None and obs.expires_at <= ref_time
        ]
        for obs_id in expired_ids:
            removed = self._by_id.pop(obs_id)
            self._id_by_canonical.pop(removed.canonical_key, None)
            fp_key = (removed.workspace_id, removed.content_fingerprint)
            if self._first_id_by_fingerprint.get(fp_key) == obs_id:
                self._first_id_by_fingerprint.pop(fp_key, None)
        return len(expired_ids)

    def upsert_connection_state(self, state: SourceConnectionState) -> SourceConnectionState:
        key = (
            state.workspace_id,
            state.project_id,
            state.source_type.value,
            state.connection_name,
        )
        copy = state.model_copy(deep=True)
        copy.updated_at = utc_now()
        self._connections[key] = copy
        return copy.model_copy(deep=True)

    def get_connection_state(
        self,
        *,
        workspace_id: str,
        project_id: str,
        source_type: str,
        connection_name: str,
    ) -> SourceConnectionState | None:
        state = self._connections.get((workspace_id, project_id, source_type, connection_name))
        return state.model_copy(deep=True) if state else None


class SupabaseObservationStore(ObservationStore):
    """Supabase-backed store for `public.source_observations` and `source_connections`."""

    def __init__(self, client: Any | None = None) -> None:
        if client is not None:
            self._client = client
            return
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL

        if not SUPABASE_URL or not SUPABASE_KEY:
            raise ValueError("SUPABASE_URL and SUPABASE_KEY are required for SupabaseObservationStore.")
        self._client = create_client(SUPABASE_URL, SUPABASE_KEY)

    def _canonical_exists(self, obs: CanonicalObservation) -> bool:
        resp = (
            self._client.table(OBSERVATIONS_TABLE)
            .select("id")
            .eq("workspace_id", obs.workspace_id)
            .eq("source_type", obs.source_type.value)
            .eq("external_id", obs.external_id)
            .limit(1)
            .execute()
        )
        return bool(resp.data)

    def _find_first_by_fingerprint(self, workspace_id: str, fingerprint: str) -> str | None:
        resp = (
            self._client.table(OBSERVATIONS_TABLE)
            .select("id")
            .eq("workspace_id", workspace_id)
            .eq("content_fingerprint", fingerprint)
            .eq("is_duplicate_content", False)
            .order("created_at", desc=False)
            .limit(1)
            .execute()
        )
        if resp.data:
            return resp.data[0]["id"]
        return None

    def ingest_observations(
        self,
        observations: list[CanonicalObservation],
        *,
        source_type: str = "synthetic",
        connection_name: str = "manual",
        next_cursor: str | None = None,
        initial_errors: list[str] | None = None,
    ) -> IngestionReport:
        errors = list(initial_errors or [])
        report = IngestionReport(
            source_type=source_type,
            connection_name=connection_name,
            fetched=len(observations) + len(errors),
            rejected=len(errors),
            next_cursor=next_cursor,
            errors=errors,
        )

        for obs in observations:
            if self._canonical_exists(obs):
                report.exact_duplicates += 1
                continue

            stored = obs.model_copy(deep=True)
            original_id = self._find_first_by_fingerprint(
                stored.workspace_id, stored.content_fingerprint
            )
            if original_id is not None:
                stored.is_duplicate_content = True
                stored.duplicate_of_id = original_id
            else:
                stored.is_duplicate_content = False
                stored.duplicate_of_id = None

            try:
                self._client.table(OBSERVATIONS_TABLE).insert(stored.to_db_row()).execute()
            except Exception as exc:
                msg = str(exc)
                if "23505" in msg or "duplicate key" in msg.lower():
                    report.exact_duplicates += 1
                    continue
                logger.error("Failed to insert observation %s: %s", stored.external_id, exc)
                report.rejected += 1
                report.errors.append(f"{stored.external_id}: {sanitize_error_message(msg)}")
                continue

            if stored.is_duplicate_content:
                report.fingerprint_matches += 1
            report.inserted += 1
            if stored.classification_status == ClassificationStatus.QUEUED:
                report.queued += 1

        return report

    def get_by_id(self, obs_id: str) -> CanonicalObservation | None:
        resp = (
            self._client.table(OBSERVATIONS_TABLE)
            .select("*")
            .eq("id", obs_id)
            .limit(1)
            .execute()
        )
        if not resp.data:
            return None
        return CanonicalObservation.model_validate(resp.data[0])

    def list_claimable_for_classification(
        self,
        *,
        workspace_id: str = "default",
        limit: int = 25,
        now: datetime | None = None,
    ) -> list[CanonicalObservation]:
        ref_iso = (now or utc_now()).isoformat()
        resp = (
            self._client.table(OBSERVATIONS_TABLE)
            .select("*")
            .eq("workspace_id", workspace_id)
            .or_(
                f"classification_status.eq.queued,"
                f"and(classification_status.eq.failed_retryable,next_retry_at.lte.{ref_iso})"
            )
            .order("created_at", desc=False)
            .limit(max(1, limit))
            .execute()
        )
        return [CanonicalObservation.model_validate(row) for row in (resp.data or [])]

    def transition_status(
        self,
        obs_id: str,
        to_status: ClassificationStatus,
        *,
        error_message: str | None = None,
        max_attempts: int = 3,
        base_backoff_seconds: int = 30,
        now: datetime | None = None,
    ) -> CanonicalObservation:
        current = self.get_by_id(obs_id)
        if current is None:
            raise KeyError(f"Observation not found: {obs_id}")

        ref_time = now or utc_now()
        final_status, attempt_count, next_retry_at, last_error = _compute_transition_fields(
            current,
            to_status,
            error_message=error_message,
            max_attempts=max_attempts,
            base_backoff_seconds=base_backoff_seconds,
            now=ref_time,
        )

        payload = {
            "classification_status": final_status.value,
            "attempt_count": attempt_count,
            "next_retry_at": next_retry_at.isoformat() if next_retry_at else None,
            "last_error": last_error,
            "updated_at": ref_time.isoformat(),
        }
        resp = (
            self._client.table(OBSERVATIONS_TABLE)
            .update(payload)
            .eq("id", obs_id)
            .execute()
        )
        if resp.data:
            return CanonicalObservation.model_validate(resp.data[0])
        current.classification_status = final_status
        current.attempt_count = attempt_count
        current.next_retry_at = next_retry_at
        current.last_error = last_error
        current.updated_at = ref_time
        return current

    def delete_expired(self, *, now: datetime | None = None) -> int:
        ref_iso = (now or utc_now()).isoformat()
        resp = (
            self._client.table(OBSERVATIONS_TABLE)
            .delete()
            .lte("expires_at", ref_iso)
            .execute()
        )
        return len(resp.data or [])

    def upsert_connection_state(self, state: SourceConnectionState) -> SourceConnectionState:
        copy = state.model_copy(deep=True)
        copy.updated_at = utc_now()
        resp = (
            self._client.table(CONNECTIONS_TABLE)
            .upsert(
                copy.to_db_row(include_id=False),
                on_conflict="workspace_id,project_id,source_type,connection_name",
            )
            .execute()
        )
        if resp.data:
            return SourceConnectionState.model_validate(resp.data[0])
        return copy

    def get_connection_state(
        self,
        *,
        workspace_id: str,
        project_id: str,
        source_type: str,
        connection_name: str,
    ) -> SourceConnectionState | None:
        resp = (
            self._client.table(CONNECTIONS_TABLE)
            .select("*")
            .eq("workspace_id", workspace_id)
            .eq("project_id", project_id)
            .eq("source_type", source_type)
            .eq("connection_name", connection_name)
            .limit(1)
            .execute()
        )
        if not resp.data:
            return None
        return SourceConnectionState.model_validate(resp.data[0])
