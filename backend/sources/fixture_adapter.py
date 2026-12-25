"""First-party CSV/JSON fixture adapter (synthetic or consented research inputs)."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.sources.base import SourceAdapter
from backend.sources.schema import (
    AccessScope,
    CanonicalObservation,
    PermissionStatus,
    SourceType,
    utc_now,
)

# Allowlisted contextual metadata keys — avoids persisting unnecessary identifiers
# or personal profile data.
_ALLOWED_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "segment_hint",
        "topic",
        "tags",
        "batch",
        "channel_label",
        "sample_label",
        "cohort",
    }
)


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_tags(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [part.strip() for part in value.split(",") if part.strip()]
    return []


class FixtureAdapter(SourceAdapter):
    """Reads CSV or JSON files of synthetic fixtures or consented research data."""

    def __init__(
        self,
        file_path: str | Path,
        *,
        default_source_type: SourceType = SourceType.SYNTHETIC,
        default_access_scope: AccessScope = AccessScope.PRIVATE_IMPORT,
        default_retention_policy: str = "standard_90d",
        permission_status: PermissionStatus = PermissionStatus.SYNTHETIC,
        enabled: bool = True,
        connection_name: str | None = None,
    ) -> None:
        self.file_path = Path(file_path)
        self.source_type = default_source_type
        self.default_access_scope = default_access_scope
        self.default_retention_policy = default_retention_policy
        self.permission_status = permission_status
        self.enabled = enabled
        self.connection_name = connection_name or f"fixture:{self.file_path.name}"

    def _load_records(self) -> list[dict[str, Any]]:
        if not self.file_path.exists():
            raise FileNotFoundError(f"Fixture file not found: {self.file_path}")

        suffix = self.file_path.suffix.lower()
        if suffix == ".json":
            with self.file_path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("observations"), list):
                return data["observations"]
            if isinstance(data, list):
                return data
            raise ValueError(
                f"JSON fixture {self.file_path} must be a list or an object with 'observations'."
            )

        if suffix == ".csv":
            with self.file_path.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                return [dict(row) for row in reader]

        raise ValueError(f"Unsupported fixture format '{suffix}'. Use .json or .csv.")

    def fetch(
        self,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        records = self._load_records()
        start_idx = 0
        if cursor is not None and str(cursor).strip() != "":
            start_idx = max(0, int(cursor))

        end_idx = len(records) if limit is None else min(len(records), start_idx + max(0, limit))
        batch = records[start_idx:end_idx]
        next_cursor = str(end_idx)
        return batch, next_cursor

    def normalize(
        self,
        raw_record: dict[str, Any],
        *,
        workspace_id: str = "default",
        project_id: str = "default",
    ) -> CanonicalObservation:
        if not isinstance(raw_record, dict):
            raise ValueError(f"Expected dict record, got {type(raw_record).__name__}.")

        external_id = (
            raw_record.get("external_id")
            or raw_record.get("id")
            or raw_record.get("post_id")
            or ""
        )
        body = (
            raw_record.get("body")
            or raw_record.get("text")
            or raw_record.get("content")
            or ""
        )
        title = raw_record.get("title")
        source_url_or_ref = (
            raw_record.get("source_url_or_ref")
            or raw_record.get("url")
            or f"fixture://{self.file_path.name}/{external_id}"
        )

        raw_source_type = raw_record.get("source_type")
        if raw_source_type:
            source_type = SourceType(str(raw_source_type).strip().lower())
        else:
            source_type = self.source_type

        raw_scope = raw_record.get("access_scope")
        access_scope = (
            AccessScope(str(raw_scope).strip().lower())
            if raw_scope
            else self.default_access_scope
        )

        published_at = _parse_datetime(
            raw_record.get("published_at") or raw_record.get("created_at")
        )
        expires_at = _parse_datetime(raw_record.get("expires_at"))

        metadata: dict[str, Any] = {}
        raw_meta = raw_record.get("raw_metadata") or raw_record.get("metadata")
        if isinstance(raw_meta, dict):
            for key, val in raw_meta.items():
                if key in _ALLOWED_METADATA_KEYS:
                    metadata[key] = val
        for key in _ALLOWED_METADATA_KEYS:
            if key in raw_record and raw_record[key] not in (None, ""):
                metadata[key] = _parse_tags(raw_record[key]) if key == "tags" else raw_record[key]

        return CanonicalObservation(
            workspace_id=workspace_id,
            project_id=project_id,
            source_type=source_type,
            external_id=str(external_id).strip(),
            source_url_or_ref=str(source_url_or_ref).strip() if source_url_or_ref else None,
            title=str(title).strip() if title not in (None, "") else None,
            body=str(body).strip(),
            language=str(raw_record.get("language") or "en").strip(),
            published_at=published_at,
            retrieved_at=utc_now(),
            retention_policy=str(
                raw_record.get("retention_policy") or self.default_retention_policy
            ).strip(),
            expires_at=expires_at,
            access_scope=access_scope,
            raw_metadata=metadata,
        )
