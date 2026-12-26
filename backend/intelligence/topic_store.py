"""Per-workspace dynamic topic configuration store (multi-tenant, multi-niche)."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from backend.sources.schema import utc_now

TOPICS_TABLE = "project_topics"


def slugify_project_id(text: str) -> str:
    """Turn a free-form topic phrase like 'Invoice Chasing!' into 'invoice-chasing'."""
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    slug = slug[:48].strip("-")
    return slug or f"topic-{uuid4().hex[:6]}"


class ProjectTopicRecord(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    workspace_id: str = Field(min_length=1, max_length=64)
    project_id: str = Field(min_length=2, max_length=64)
    query: str = Field(min_length=2, max_length=120)
    se_site: str = Field(default="pm", min_length=2, max_length=40)
    hn_tags: str = Field(default="story", min_length=2, max_length=40)
    exact_phrase: bool = True
    target_segment: str | None = None
    target_question: str | None = None
    fetch_limit: int = Field(default=5, ge=1, le=20)
    score_limit: int = Field(default=6, ge=0, le=20)
    enabled: bool = True
    last_scanned_at: datetime | None = None
    last_status: str = "never"
    last_error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    def to_db_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "query": self.query,
            "se_site": self.se_site.lower(),
            "hn_tags": self.hn_tags,
            "exact_phrase": self.exact_phrase,
            "target_segment": self.target_segment,
            "target_question": self.target_question,
            "fetch_limit": self.fetch_limit,
            "score_limit": self.score_limit,
            "enabled": self.enabled,
            "last_scanned_at": self.last_scanned_at.isoformat() if self.last_scanned_at else None,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "updated_at": self.updated_at.isoformat(),
        }


class TopicStore(ABC):
    @abstractmethod
    def list_topics(
        self,
        *,
        workspace_id: str | None = None,
        enabled_only: bool = False,
    ) -> list[ProjectTopicRecord]:
        ...

    @abstractmethod
    def get_topic(self, topic_id: str) -> ProjectTopicRecord | None:
        ...

    @abstractmethod
    def upsert_topic(self, topic: ProjectTopicRecord) -> ProjectTopicRecord:
        ...

    @abstractmethod
    def update_topic(self, topic_id: str, updates: dict[str, Any]) -> ProjectTopicRecord | None:
        ...

    @abstractmethod
    def delete_topic(self, topic_id: str) -> bool:
        ...


class InMemoryTopicStore(TopicStore):
    def __init__(self) -> None:
        self._by_id: dict[str, ProjectTopicRecord] = {}
        self._id_by_key: dict[tuple[str, str], str] = {}

    def list_topics(
        self,
        *,
        workspace_id: str | None = None,
        enabled_only: bool = False,
    ) -> list[ProjectTopicRecord]:
        items = []
        for t in self._by_id.values():
            if workspace_id is not None and t.workspace_id != workspace_id:
                continue
            if enabled_only and not t.enabled:
                continue
            items.append(t.model_copy(deep=True))
        items.sort(key=lambda r: r.created_at)
        return items

    def get_topic(self, topic_id: str) -> ProjectTopicRecord | None:
        t = self._by_id.get(topic_id)
        return t.model_copy(deep=True) if t else None

    def upsert_topic(self, topic: ProjectTopicRecord) -> ProjectTopicRecord:
        key = (topic.workspace_id, topic.project_id)
        existing_id = self._id_by_key.get(key)
        copy = topic.model_copy(deep=True)
        if existing_id is not None:
            copy.id = existing_id
            copy.created_at = self._by_id[existing_id].created_at
        copy.updated_at = utc_now()
        self._by_id[copy.id] = copy
        self._id_by_key[key] = copy.id
        return copy.model_copy(deep=True)

    def update_topic(self, topic_id: str, updates: dict[str, Any]) -> ProjectTopicRecord | None:
        existing = self._by_id.get(topic_id)
        if existing is None:
            return None
        merged = existing.model_copy(update={**updates, "updated_at": utc_now()})
        self._by_id[topic_id] = merged
        return merged.model_copy(deep=True)

    def delete_topic(self, topic_id: str) -> bool:
        existing = self._by_id.pop(topic_id, None)
        if existing is None:
            return False
        self._id_by_key.pop((existing.workspace_id, existing.project_id), None)
        return True


class SupabaseTopicStore(TopicStore):
    def __init__(self, client: Any | None = None) -> None:
        if client is not None:
            self._client = client
            return
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL

        if not SUPABASE_URL or not SUPABASE_KEY:
            raise ValueError("SUPABASE_URL and SUPABASE_KEY are required.")
        self._client = create_client(SUPABASE_URL, SUPABASE_KEY)

    def list_topics(
        self,
        *,
        workspace_id: str | None = None,
        enabled_only: bool = False,
    ) -> list[ProjectTopicRecord]:
        q = self._client.table(TOPICS_TABLE).select("*")
        if workspace_id is not None:
            q = q.eq("workspace_id", workspace_id)
        if enabled_only:
            q = q.eq("enabled", True)
        resp = q.order("created_at", desc=False).execute()
        return [ProjectTopicRecord.model_validate(row) for row in (resp.data or [])]

    def get_topic(self, topic_id: str) -> ProjectTopicRecord | None:
        resp = self._client.table(TOPICS_TABLE).select("*").eq("id", topic_id).limit(1).execute()
        return ProjectTopicRecord.model_validate(resp.data[0]) if resp.data else None

    def upsert_topic(self, topic: ProjectTopicRecord) -> ProjectTopicRecord:
        copy = topic.model_copy(deep=True)
        copy.updated_at = utc_now()
        payload = copy.to_db_row()
        payload.pop("id", None)  # Allow conflict target (workspace_id, project_id) to keep existing id
        resp = (
            self._client.table(TOPICS_TABLE)
            .upsert(payload, on_conflict="workspace_id,project_id")
            .execute()
        )
        return ProjectTopicRecord.model_validate(resp.data[0]) if resp.data else copy

    def update_topic(self, topic_id: str, updates: dict[str, Any]) -> ProjectTopicRecord | None:
        payload = {**updates, "updated_at": utc_now().isoformat()}
        if "last_scanned_at" in payload and isinstance(payload["last_scanned_at"], datetime):
            payload["last_scanned_at"] = payload["last_scanned_at"].isoformat()
        resp = self._client.table(TOPICS_TABLE).update(payload).eq("id", topic_id).execute()
        return ProjectTopicRecord.model_validate(resp.data[0]) if resp.data else None

    def delete_topic(self, topic_id: str) -> bool:
        resp = self._client.table(TOPICS_TABLE).delete().eq("id", topic_id).execute()
        return bool(resp.data)
