"""Official free Hacker News (Algolia Search API) read-only source adapter.

Uses https://hn.algolia.com/api/v1/search_by_date — completely free, public,
no API key required, no scraping. Omits author usernames to avoid storing
unnecessary personal identifiers.
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any

import requests

from backend.sources.base import SourceAdapter
from backend.sources.schema import (
    AccessScope,
    CanonicalObservation,
    ConnectionStatus,
    PermissionStatus,
    SourceType,
    utc_now,
)

HN_ALGOLIA_SEARCH_URL = "https://hn.algolia.com/api/v1/search_by_date"
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


class SourceFetchError(RuntimeError):
    """Raised when an upstream permitted API call fails."""

    def __init__(self, message: str, *, connection_status: ConnectionStatus = ConnectionStatus.ERROR) -> None:
        super().__init__(message)
        self.connection_status = connection_status


def _strip_html(raw: str | None) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(str(raw))
    # Preserve basic separation when removing block/paragraph HTML tags
    spaced = _TAG_RE.sub(" ", unescaped)
    return _WS_RE.sub(" ", spaced).strip()


def _parse_iso_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


class HackerNewsAdapter(SourceAdapter):
    """Read-only adapter for the official public Hacker News Algolia API."""

    source_type = SourceType.HACKER_NEWS

    def __init__(
        self,
        query: str,
        *,
        tags: str = "(story,comment)",
        topic: str | None = None,
        segment_hint: str | None = None,
        hits_per_page: int = 10,
        exact_phrase: bool = False,
        restrict_title: bool = False,
        min_body_chars: int = 0,
        permission_status: PermissionStatus = PermissionStatus.APPROVED,
        enabled: bool = True,
        connection_name: str | None = None,
        timeout: float = 15.0,
        get_fn: Any | None = None,
    ) -> None:
        self.query = query.strip()
        if not self.query:
            raise ValueError("HackerNewsAdapter requires a non-empty query.")
        self.tags = tags
        self.topic = topic
        self.segment_hint = segment_hint
        self.hits_per_page = max(1, min(50, int(hits_per_page)))
        self.exact_phrase = exact_phrase
        self.restrict_title = restrict_title
        self.min_body_chars = max(0, int(min_body_chars))
        self.permission_status = permission_status
        self.enabled = enabled
        safe_q = re.sub(r"[^a-z0-9]+", "_", self.query.lower()).strip("_")[:32]
        self.connection_name = connection_name or f"hn:{safe_q}"
        self.timeout = timeout
        self._get = get_fn or requests.get

    def fetch(
        self,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        per_page = min(self.hits_per_page, max(1, int(limit))) if limit else self.hits_per_page
        effective_query = (
            f'"{self.query}"'
            if self.exact_phrase and not (self.query.startswith('"') and self.query.endswith('"'))
            else self.query
        )
        params: dict[str, Any] = {
            "query": effective_query,
            "tags": self.tags,
            "hitsPerPage": per_page,
        }
        if self.restrict_title:
            params["restrictSearchableAttributes"] = "title"
        if cursor and str(cursor).strip().isdigit():
            params["numericFilters"] = f"created_at_i>{int(cursor)}"

        try:
            resp = self._get(
                HN_ALGOLIA_SEARCH_URL,
                params=params,
                headers={"User-Agent": "SignalRadar/2.0 (read-only research)"},
                timeout=self.timeout,
            )
        except requests.exceptions.Timeout as exc:
            raise SourceFetchError("HN Algolia timeout", connection_status=ConnectionStatus.TIMEOUT) from exc
        except requests.exceptions.RequestException as exc:
            raise SourceFetchError(f"HN Algolia network error: {type(exc).__name__}") from exc

        status = int(getattr(resp, "status_code", 0))
        if status == 429:
            raise SourceFetchError("HN Algolia HTTP 429 rate limited", connection_status=ConnectionStatus.RATE_LIMITED)
        if status != 200:
            raise SourceFetchError(f"HN Algolia HTTP {status}")

        try:
            hits = resp.json().get("hits", [])
        except Exception as exc:
            raise SourceFetchError("Invalid JSON from HN Algolia API") from exc

        if not isinstance(hits, list):
            hits = []

        max_ts: int | None = int(cursor) if cursor and str(cursor).strip().isdigit() else None
        for hit in hits:
            if isinstance(hit, dict) and hit.get("created_at_i") is not None:
                try:
                    ts = int(hit["created_at_i"])
                    max_ts = ts if max_ts is None else max(max_ts, ts)
                except (TypeError, ValueError):
                    pass

        next_cursor = str(max_ts) if max_ts is not None else cursor
        return hits, next_cursor

    def normalize(
        self,
        raw_record: dict[str, Any],
        *,
        workspace_id: str = "default",
        project_id: str = "default",
    ) -> CanonicalObservation:
        if not isinstance(raw_record, dict):
            raise ValueError("Expected dict hit from HN Algolia API.")

        object_id = str(raw_record.get("objectID") or "").strip()
        if not object_id:
            raise ValueError("Missing objectID in HN hit.")

        title = _strip_html(raw_record.get("title") or raw_record.get("story_title")) or None
        raw_body = (
            raw_record.get("comment_text")
            or raw_record.get("story_text")
            or ""
        )
        body = _strip_html(raw_body)
        if not body and title:
            body = title
        if not body:
            raise ValueError(f"HN hit {object_id} has no processable text.")
        if self.min_body_chars and len(body) < self.min_body_chars:
            raise ValueError(f"HN hit {object_id} text shorter than min_body_chars ({self.min_body_chars}).")

        metadata: dict[str, Any] = {}
        if self.topic:
            metadata["topic"] = self.topic
        if self.segment_hint:
            metadata["segment_hint"] = self.segment_hint
        metadata["channel_label"] = "hacker_news_algolia"

        # Privacy rule: intentionally ignore `author` username field.
        return CanonicalObservation(
            workspace_id=workspace_id,
            project_id=project_id,
            source_type=SourceType.HACKER_NEWS,
            external_id=object_id,
            source_url_or_ref=f"https://news.ycombinator.com/item?id={object_id}",
            title=title[:500] if title else None,
            body=body[:20000],
            language="en",
            published_at=_parse_iso_dt(raw_record.get("created_at")),
            retrieved_at=utc_now(),
            retention_policy="standard_90d",
            access_scope=AccessScope.PUBLIC_AUTHORIZED,
            raw_metadata=metadata,
        )
