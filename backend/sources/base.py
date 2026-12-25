"""Shared adapter interface and policy-gating checks for all data sources."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from backend.sources.schema import (
    CanonicalObservation,
    PERMITTED_PERMISSION_STATUSES,
    PermissionStatus,
    SourceType,
)


class PolicyBlockedError(RuntimeError):
    """Raised when an adapter is disabled or lacks confirmed source permission."""


class SourceAdapter(ABC):
    """Base contract for every permitted SignalRadar 2.0 source adapter."""

    source_type: SourceType
    connection_name: str
    enabled: bool
    permission_status: PermissionStatus

    def check_policy(self) -> None:
        """Fail closed unless this source is explicitly enabled and permitted."""
        if not self.enabled:
            raise PolicyBlockedError(
                f"Source adapter '{self.connection_name}' ({self.source_type.value}) is disabled."
            )
        if self.permission_status not in PERMITTED_PERMISSION_STATUSES:
            raise PolicyBlockedError(
                f"Source adapter '{self.connection_name}' ({self.source_type.value}) "
                f"has permission_status='{self.permission_status.value}'; "
                "must be synthetic, consented, or approved."
            )

    @abstractmethod
    def fetch(
        self,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Fetch raw permitted source records starting after *cursor*.

        Returns:
            (raw_records, next_cursor)
        """

    @abstractmethod
    def normalize(
        self,
        raw_record: dict[str, Any],
        *,
        workspace_id: str = "default",
        project_id: str = "default",
    ) -> CanonicalObservation:
        """Map one raw permitted record into a validated CanonicalObservation."""

    def collect(
        self,
        *,
        workspace_id: str = "default",
        project_id: str = "default",
        cursor: str | None = None,
        limit: int | None = None,
    ) -> tuple[list[CanonicalObservation], str | None, list[str]]:
        """Run policy check -> fetch -> normalize without crashing on single bad rows."""
        self.check_policy()
        raw_records, next_cursor = self.fetch(cursor=cursor, limit=limit)
        observations: list[CanonicalObservation] = []
        errors: list[str] = []

        for idx, raw in enumerate(raw_records):
            try:
                observations.append(
                    self.normalize(
                        raw,
                        workspace_id=workspace_id,
                        project_id=project_id,
                    )
                )
            except Exception as exc:
                errors.append(f"row[{idx}]: {exc}")

        return observations, next_cursor, errors
