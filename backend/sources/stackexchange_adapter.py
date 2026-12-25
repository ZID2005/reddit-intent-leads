"""Official free Stack Exchange API (v2.3) read-only source adapter.

Uses https://api.stackexchange.com/2.3/search/advanced — free public API
(no key required for modest daily quota, zero scraping). Omits owner/username
fields to avoid storing unnecessary personal identifiers.
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any

import requests

from backend.sources.base import SourceAdapter
from backend.sources.hn_adapter import SourceFetchError
from backend.sources.schema import (
    AccessScope,
    CanonicalObservation,
    ConnectionStatus,
    PermissionStatus,
    SourceType,
    utc_now,
)

SE_SEARCH_URL = "https://api.stackexchange.com/2.3/search/advanced"
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _strip_html(raw: str | None) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(str(raw))
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", unescaped)).strip()


class StackExchangeAdapter(SourceAdapter):
    """Read-only adapter for official Stack Exchange public question search."""

    source_type = SourceType.STACK_EXCHANGE

    def __init__(
        self,
        query: str,
        *,
        site: str = "softwareengineering",
        topic: str | None = None,
        segment_hint: str | None = None,
        page_size: int = 10,
        permission_status: PermissionStatus = PermissionStatus.APPROVED,
        enabled: bool = True,
        connection_name: str | None = None,
        timeout: float = 15.0,
        get_fn: Any | None = None,
    ) -> None:
        self.query = query.strip()
        if not self.query:
            raise ValueError("StackExchangeAdapter requires a non-empty query.")
        self.site = site.strip().lower() or "softwareengineering"
        self.topic = topic
        self.segment_hint = segment_hint
        self.page_size = max(1, min(50, int(page_size)))
        self.permission_status = permission_status
        self.enabled = enabled
        safe_q = re.sub(r"[^a-z0-9]+", "_", self.query.lower()).strip("_")[:28]
        self.connection_name = connection_name or f"se:{self.site}:{safe_q}"
        self.timeout = timeout
        self._get = get_fn or requests.get

    def fetch(
        self,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        size = min(self.page_size, max(1, int(limit))) if limit else self.page_size
        params: dict[str, Any] = {
            "order": "desc",
            "sort": "creation",
            "q": self.query,
            "site": self.site,
            "pagesize": size,
            "filter": "withbody",
        }
        if cursor and str(cursor).strip().isdigit():
            # SE `fromdate` is inclusive Unix epoch seconds; +1 avoids re-fetching cursor item.
            params["fromdate"] = int(cursor) + 1

        try:
            resp = self._get(
                SE_SEARCH_URL,
                params=params,
                headers={"User-Agent": "SignalRadar/2.0 (read-only research)"},
                timeout=self.timeout,
            )
        except requests.exceptions.Timeout as exc:
            raise SourceFetchError("Stack Exchange timeout", connection_status=ConnectionStatus.TIMEOUT) from exc
        except requests.exceptions.RequestException as exc:
            raise SourceFetchError(f"Stack Exchange network error: {type(exc).__name__}") from exc

        status = int(getattr(resp, "status_code", 0))
        if status == 429:
            raise SourceFetchError("Stack Exchange HTTP 429 rate limited", connection_status=ConnectionStatus.RATE_LIMITED)
        if status != 200:
            raise SourceFetchError(f"Stack Exchange HTTP {status}")

        try:
            payload = resp.json()
        except Exception as exc:
            raise SourceFetchError("Invalid JSON from Stack Exchange API") from exc

        if isinstance(payload, dict) and payload.get("error_id"):
            code = payload.get("error_id")
            c_status = ConnectionStatus.RATE_LIMITED if code == 502 else ConnectionStatus.ERROR
            raise SourceFetchError(f"Stack Exchange API error {code}", connection_status=c_status)

        items = payload.get("items", []) if isinstance(payload, dict) else []
        if not isinstance(items, list):
            items = []

        max_ts: int | None = int(cursor) if cursor and str(cursor).strip().isdigit() else None
        for item in items:
            if isinstance(item, dict) and item.get("creation_date") is not None:
                try:
                    ts = int(item["creation_date"])
                    max_ts = ts if max_ts is None else max(max_ts, ts)
                except (TypeError, ValueError):
                    pass

        next_cursor = str(max_ts) if max_ts is not None else cursor
        return items, next_cursor

    def normalize(
        self,
        raw_record: dict[str, Any],
        *,
        workspace_id: str = "default",
        project_id: str = "default",
    ) -> CanonicalObservation:
        if not isinstance(raw_record, dict):
            raise ValueError("Expected dict item from Stack Exchange API.")

        question_id = str(raw_record.get("question_id") or "").strip()
        if not question_id:
            raise ValueError("Missing question_id in Stack Exchange item.")

        title = _strip_html(raw_record.get("title")) or None
        body = _strip_html(raw_record.get("body"))
        if not body and title:
            body = title
        if not body:
            raise ValueError(f"Stack Exchange question {question_id} has no processable text.")

        link = raw_record.get("link") or f"https://{self.site}.stackexchange.com/questions/{question_id}"
        published_at = None
        if raw_record.get("creation_date") is not None:
            try:
                published_at = datetime.fromtimestamp(int(raw_record["creation_date"]), tz=timezone.utc)
            except (TypeError, ValueError):
                published_at = None

        metadata: dict[str, Any] = {
            "channel_label": f"stackexchange:{self.site}",
        }
        if self.topic:
            metadata["topic"] = self.topic
        if self.segment_hint:
            metadata["segment_hint"] = self.segment_hint
        raw_tags = raw_record.get("tags")
        if isinstance(raw_tags, list):
            metadata["tags"] = [str(t).strip() for t in raw_tags if str(t).strip()][:10]

        # Privacy rule: intentionally omit `owner` / display_name / profile link.
        return CanonicalObservation(
            workspace_id=workspace_id,
            project_id=project_id,
            source_type=SourceType.STACK_EXCHANGE,
            external_id=f"{self.site}:{question_id}",
            source_url_or_ref=str(link)[:1024],
            title=title[:500] if title else None,
            body=body[:20000],
            language="en",
            published_at=published_at,
            retrieved_at=utc_now(),
            retention_policy="standard_90d",
            access_scope=AccessScope.PUBLIC_AUTHORIZED,
            raw_metadata=metadata,
        )
