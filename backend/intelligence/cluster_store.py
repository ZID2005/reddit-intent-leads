"""Cluster & opportunity card storage (InMemory for tests, Supabase for live)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any
from uuid import uuid4

from backend.intelligence.clustering import (
    ClusterMemberRecord,
    ProblemClusterRecord,
    ScoredObservationBundle,
    _slugify,
    compute_cluster_rank_score,
    summarize_cluster,
)
from backend.sources.schema import utc_now

CLUSTERS_TABLE = "problem_clusters"
MEMBERS_TABLE = "cluster_members"


class ClusterStore(ABC):
    @abstractmethod
    def upsert_cluster_with_members(
        self,
        cluster: ProblemClusterRecord,
        members: list[ClusterMemberRecord],
    ) -> ProblemClusterRecord:
        """Upsert cluster card and replace its member mapping atomically-equivalent."""

    @abstractmethod
    def list_clusters(
        self,
        *,
        workspace_id: str = "default",
        project_id: str | None = "default",
    ) -> list[ProblemClusterRecord]:
        """Return clusters for workspace (optionally filtered by project_id) ordered by rank score."""

    @abstractmethod
    def get_cluster(self, cluster_id: str) -> ProblemClusterRecord | None:
        """Return a single cluster by ID."""

    @abstractmethod
    def list_members(self, cluster_id: str) -> list[ClusterMemberRecord]:
        """Return members linked to a cluster."""

    @abstractmethod
    def set_saved(self, cluster_id: str, is_saved: bool) -> ProblemClusterRecord:
        """Toggle saved flag on an opportunity card."""

    @abstractmethod
    def delete_cluster(self, cluster_id: str) -> None:
        """Delete a cluster (used after manual merge)."""


class InMemoryClusterStore(ClusterStore):
    def __init__(self) -> None:
        self._clusters: dict[str, ProblemClusterRecord] = {}
        self._key_to_id: dict[tuple[str, str, str], str] = {}
        self._members: dict[str, list[ClusterMemberRecord]] = {}

    def upsert_cluster_with_members(
        self,
        cluster: ProblemClusterRecord,
        members: list[ClusterMemberRecord],
    ) -> ProblemClusterRecord:
        key = (cluster.workspace_id, cluster.project_id, cluster.cluster_key)
        existing_id = self._key_to_id.get(key)
        stored = cluster.model_copy(deep=True)
        if existing_id is not None:
            stored.id = existing_id
            stored.is_saved = self._clusters[existing_id].is_saved
        self._clusters[stored.id] = stored
        self._key_to_id[key] = stored.id
        self._members[stored.id] = [
            m.model_copy(update={"cluster_id": stored.id}, deep=True) for m in members
        ]
        return stored.model_copy(deep=True)

    def list_clusters(
        self,
        *,
        workspace_id: str = "default",
        project_id: str | None = "default",
    ) -> list[ProblemClusterRecord]:
        items = [
            c.model_copy(deep=True)
            for c in self._clusters.values()
            if c.workspace_id == workspace_id and (project_id is None or c.project_id == project_id)
        ]
        items.sort(key=compute_cluster_rank_score, reverse=True)
        return items

    def get_cluster(self, cluster_id: str) -> ProblemClusterRecord | None:
        c = self._clusters.get(cluster_id)
        return c.model_copy(deep=True) if c else None

    def list_members(self, cluster_id: str) -> list[ClusterMemberRecord]:
        return [m.model_copy(deep=True) for m in self._members.get(cluster_id, [])]

    def set_saved(self, cluster_id: str, is_saved: bool) -> ProblemClusterRecord:
        c = self._clusters.get(cluster_id)
        if c is None:
            raise KeyError(f"Cluster not found: {cluster_id}")
        c.is_saved = is_saved
        c.updated_at = utc_now()
        return c.model_copy(deep=True)

    def delete_cluster(self, cluster_id: str) -> None:
        c = self._clusters.pop(cluster_id, None)
        if c is not None:
            self._key_to_id.pop((c.workspace_id, c.project_id, c.cluster_key), None)
        self._members.pop(cluster_id, None)


class SupabaseClusterStore(ClusterStore):
    def __init__(self, client: Any | None = None) -> None:
        if client is not None:
            self._client = client
            return
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL

        if not SUPABASE_URL or not SUPABASE_KEY:
            raise ValueError("SUPABASE_URL and SUPABASE_KEY are required for SupabaseClusterStore.")
        self._client = create_client(SUPABASE_URL, SUPABASE_KEY)

    def upsert_cluster_with_members(
        self,
        cluster: ProblemClusterRecord,
        members: list[ClusterMemberRecord],
    ) -> ProblemClusterRecord:
        payload = cluster.to_db_row()
        resp = (
            self._client.table(CLUSTERS_TABLE)
            .upsert(payload, on_conflict="workspace_id,project_id,cluster_key")
            .execute()
        )
        stored = (
            ProblemClusterRecord.model_validate(resp.data[0])
            if resp.data
            else cluster.model_copy(deep=True)
        )
        self._client.table(MEMBERS_TABLE).delete().eq("cluster_id", stored.id).execute()
        if members:
            rows = [
                m.model_copy(update={"cluster_id": stored.id}).to_db_row()
                for m in members
            ]
            self._client.table(MEMBERS_TABLE).insert(rows).execute()
        return stored

    def list_clusters(
        self,
        *,
        workspace_id: str = "default",
        project_id: str | None = "default",
    ) -> list[ProblemClusterRecord]:
        q = self._client.table(CLUSTERS_TABLE).select("*").eq("workspace_id", workspace_id)
        if project_id is not None:
            q = q.eq("project_id", project_id)
        resp = q.execute()
        items = [ProblemClusterRecord.model_validate(row) for row in (resp.data or [])]
        items.sort(key=compute_cluster_rank_score, reverse=True)
        return items

    def get_cluster(self, cluster_id: str) -> ProblemClusterRecord | None:
        resp = (
            self._client.table(CLUSTERS_TABLE)
            .select("*")
            .eq("id", cluster_id)
            .limit(1)
            .execute()
        )
        if not resp.data:
            return None
        return ProblemClusterRecord.model_validate(resp.data[0])

    def list_members(self, cluster_id: str) -> list[ClusterMemberRecord]:
        resp = (
            self._client.table(MEMBERS_TABLE)
            .select("*")
            .eq("cluster_id", cluster_id)
            .execute()
        )
        return [ClusterMemberRecord.model_validate(row) for row in (resp.data or [])]

    def set_saved(self, cluster_id: str, is_saved: bool) -> ProblemClusterRecord:
        resp = (
            self._client.table(CLUSTERS_TABLE)
            .update({"is_saved": is_saved, "updated_at": utc_now().isoformat()})
            .eq("id", cluster_id)
            .execute()
        )
        if not resp.data:
            raise KeyError(f"Cluster not found: {cluster_id}")
        return ProblemClusterRecord.model_validate(resp.data[0])

    def delete_cluster(self, cluster_id: str) -> None:
        self._client.table(CLUSTERS_TABLE).delete().eq("id", cluster_id).execute()


def merge_clusters(
    cluster_store: ClusterStore,
    source_cluster_id: str,
    target_cluster_id: str,
    bundles_by_obs_id: dict[str, ScoredObservationBundle],
    *,
    now: datetime | None = None,
) -> ProblemClusterRecord:
    """Merge *source_cluster_id* into *target_cluster_id* and record history."""
    if source_cluster_id == target_cluster_id:
        raise ValueError("Cannot merge a cluster into itself.")
    src = cluster_store.get_cluster(source_cluster_id)
    tgt = cluster_store.get_cluster(target_cluster_id)
    if src is None or tgt is None:
        raise KeyError("Source or target cluster not found.")

    src_members = cluster_store.list_members(source_cluster_id)
    tgt_members = cluster_store.list_members(target_cluster_id)
    merged_obs_ids = list({m.observation_id for m in tgt_members} | {m.observation_id for m in src_members})
    merged_bundles = [bundles_by_obs_id[oid] for oid in merged_obs_ids if oid in bundles_by_obs_id]

    updated, members = summarize_cluster(
        tgt,
        merged_bundles,
        now=now,
        event="manual_merge",
        event_note=f"Merged from {src.cluster_key}",
    )
    manual_members = [
        m.model_copy(update={"membership_source": "manual_merge"}) for m in members
    ]
    saved = cluster_store.upsert_cluster_with_members(updated, manual_members)
    cluster_store.delete_cluster(source_cluster_id)
    return saved


def split_cluster(
    cluster_store: ClusterStore,
    cluster_id: str,
    observation_ids: list[str],
    new_issue_statement: str,
    bundles_by_obs_id: dict[str, ScoredObservationBundle],
    *,
    now: datetime | None = None,
) -> tuple[ProblemClusterRecord, ProblemClusterRecord]:
    """Split selected observations out of *cluster_id* into a new cluster with history."""
    original = cluster_store.get_cluster(cluster_id)
    if original is None:
        raise KeyError(f"Cluster not found: {cluster_id}")

    existing_members = cluster_store.list_members(cluster_id)
    existing_ids = {m.observation_id for m in existing_members}
    move_ids = {oid for oid in observation_ids if oid in existing_ids}
    keep_ids = existing_ids - move_ids

    if not move_ids or not keep_ids:
        raise ValueError("Split must leave at least one observation in both clusters.")

    keep_bundles = [bundles_by_obs_id[oid] for oid in keep_ids if oid in bundles_by_obs_id]
    move_bundles = [bundles_by_obs_id[oid] for oid in move_ids if oid in bundles_by_obs_id]

    ref_time = now or utc_now()
    new_key = f"split:{_slugify(new_issue_statement)}:{str(uuid4())[:6]}"
    new_base = ProblemClusterRecord(
        workspace_id=original.workspace_id,
        project_id=original.project_id,
        cluster_key=new_key,
        issue_statement=new_issue_statement.strip(),
        created_at=ref_time,
        updated_at=ref_time,
    )

    updated_orig, orig_members = summarize_cluster(
        original,
        keep_bundles,
        now=ref_time,
        event="manual_split",
        event_note=f"Split {len(move_ids)} observation(s) to {new_key}",
    )
    updated_new, new_members = summarize_cluster(
        new_base,
        move_bundles,
        now=ref_time,
        event="manual_split",
        event_note=f"Split from {original.cluster_key}",
    )
    new_members = [m.model_copy(update={"membership_source": "manual_split"}) for m in new_members]

    saved_orig = cluster_store.upsert_cluster_with_members(updated_orig, orig_members)
    saved_new = cluster_store.upsert_cluster_with_members(updated_new, new_members)
    return saved_orig, saved_new
