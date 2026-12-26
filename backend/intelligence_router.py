"""FastAPI router for SignalRadar 2.0 Phase 3 (Signals, Opportunities, Alternatives).

NOTE: Client-facing routes read via the backend's `service_role` Supabase client
so `problem_clusters`, `signal_scores`, `evidence_refs`, and `source_observations`
remain default-deny for `anon`/`authenticated` until Phase 5 JWT + workspace RLS.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.auth_deps import (
    enforce_workspace_access,
    get_verified_user_id,
    require_admin_or_verified_user,
)

from backend.intelligence.cluster_store import (
    ClusterStore,
    SupabaseClusterStore,
    merge_clusters,
    split_cluster,
)
from backend.intelligence.clustering import (
    ScoredObservationBundle,
    build_alternatives_summary,
    build_clusters,
    compute_cluster_rank_score,
)
from backend.intelligence.schema import EvidenceRef, SignalScoreRecord
from backend.intelligence.topic_store import (
    ProjectTopicRecord,
    SupabaseTopicStore,
    TopicStore,
    slugify_project_id,
)
from backend.sources.schema import CanonicalObservation

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/intelligence", tags=["Intelligence v2"])

# Injectable store/loader hooks so tests run 100% offline with InMemory stores.
_cluster_store_override: ClusterStore | None = None
_topic_store_override: TopicStore | None = None
_bundle_loader_override: Any | None = None
_health_loader_override: Any | None = None
_workspace_store_override: Any | None = None
_projects_loader_override: Any | None = None
_purge_fn_override: Any | None = None


def _get_topic_store() -> TopicStore:
    if _topic_store_override is not None:
        return _topic_store_override
    return SupabaseTopicStore()


def _get_cluster_store() -> ClusterStore:
    if _cluster_store_override is not None:
        return _cluster_store_override
    return SupabaseClusterStore()


def _load_bundles_from_supabase(
    workspace_id: str,
    project_id: str | None = None,
) -> tuple[list[CanonicalObservation], dict[str, SignalScoreRecord], dict[str, list[EvidenceRef]]]:
    from supabase import create_client
    from backend.config import SUPABASE_KEY, SUPABASE_URL

    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError("SUPABASE_URL and SUPABASE_KEY are required.")
    client = create_client(SUPABASE_URL, SUPABASE_KEY)

    q = client.table("source_observations").select("*").eq("workspace_id", workspace_id)
    if project_id:
        q = q.eq("project_id", project_id)
    obs_rows = q.order("created_at", desc=True).execute().data or []
    observations = [CanonicalObservation.model_validate(r) for r in obs_rows]

    score_rows = (
        client.table("signal_scores")
        .select("*")
        .eq("workspace_id", workspace_id)
        .order("created_at", desc=True)
        .execute()
        .data
        or []
    )
    latest_score_by_obs: dict[str, SignalScoreRecord] = {}
    for row in score_rows:
        sc = SignalScoreRecord.model_validate(row)
        if sc.observation_id not in latest_score_by_obs:
            latest_score_by_obs[sc.observation_id] = sc

    ref_rows = (
        client.table("evidence_refs")
        .select("*")
        .eq("workspace_id", workspace_id)
        .execute()
        .data
        or []
    )
    refs_by_score: dict[str, list[EvidenceRef]] = {}
    for row in ref_rows:
        rf = EvidenceRef.model_validate(row)
        refs_by_score.setdefault(rf.signal_score_id, []).append(rf)

    return observations, latest_score_by_obs, refs_by_score


def _load_all(
    workspace_id: str,
    project_id: str | None = None,
) -> tuple[list[CanonicalObservation], dict[str, SignalScoreRecord], dict[str, list[EvidenceRef]]]:
    if _bundle_loader_override is not None:
        return _bundle_loader_override(workspace_id, project_id)
    return _load_bundles_from_supabase(workspace_id, project_id)


def _to_scored_bundles(
    observations: list[CanonicalObservation],
    scores_by_obs: dict[str, SignalScoreRecord],
    refs_by_score: dict[str, list[EvidenceRef]],
) -> list[ScoredObservationBundle]:
    bundles: list[ScoredObservationBundle] = []
    for obs in observations:
        score = scores_by_obs.get(obs.id)
        if score is None:
            continue
        bundles.append(
            ScoredObservationBundle(
                observation=obs,
                score=score,
                evidence_refs=refs_by_score.get(score.id, []),
            )
        )
    return bundles


class RebuildRequest(BaseModel):
    workspace_id: str = "synthetic-demo"
    project_id: str = "design-approvals"


class SaveToggleRequest(BaseModel):
    is_saved: bool


class MergeClustersRequest(BaseModel):
    workspace_id: str = "synthetic-demo"
    project_id: str = "design-approvals"
    source_cluster_id: str
    target_cluster_id: str


class SplitClusterRequest(BaseModel):
    workspace_id: str = "synthetic-demo"
    project_id: str = "design-approvals"
    observation_ids: list[str] = Field(min_length=1)
    new_issue_statement: str = Field(min_length=3, max_length=240)


@router.get("/signals")
def list_signals(
    workspace_id: str = Query("synthetic-demo"),
    project_id: Optional[str] = Query("design-approvals"),
    source_type: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    min_relevance: Optional[int] = Query(None, ge=0, le=100),
    include_duplicates: bool = Query(True),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, workspace_id)
    try:
        observations, scores_by_obs, refs_by_score = _load_all(workspace_id, project_id)
    except Exception as exc:
        logger.error("Failed to load intelligence signals: %s", exc)
        raise HTTPException(status_code=500, detail="Could not load intelligence signals.")

    items: list[dict[str, Any]] = []
    for obs in observations:
        if not include_duplicates and obs.is_duplicate_content:
            continue
        if source_type and obs.source_type.value != source_type:
            continue
        if status and obs.classification_status.value != status:
            continue
        score = scores_by_obs.get(obs.id)
        if category and (score is None or score.primary_category.value != category):
            continue
        if min_relevance is not None and (
            score is None
            or score.relevance_score is None
            or score.relevance_score < min_relevance
        ):
            continue

        refs = refs_by_score.get(score.id, []) if score else []
        items.append(
            {
                "id": obs.id,
                "external_id": obs.external_id,
                "source_type": obs.source_type.value,
                "source_url_or_ref": obs.source_url_or_ref,
                "title": obs.title,
                "body": obs.body,
                "published_at": obs.published_at.isoformat() if obs.published_at else None,
                "retrieved_at": obs.retrieved_at.isoformat(),
                "classification_status": obs.classification_status.value,
                "attempt_count": obs.attempt_count,
                "last_error": obs.last_error,
                "is_duplicate_content": obs.is_duplicate_content,
                "duplicate_of_id": obs.duplicate_of_id,
                "topic": obs.raw_metadata.get("topic"),
                "segment_hint": obs.raw_metadata.get("segment_hint"),
                "score": score.model_dump(mode="json") if score else None,
                "evidence_refs": [r.model_dump(mode="json") for r in refs],
            }
        )

    return {"workspace_id": workspace_id, "project_id": project_id, "count": len(items), "items": items}


@router.get("/opportunities")
def list_opportunities(
    workspace_id: str = Query("synthetic-demo"),
    project_id: str = Query("design-approvals"),
    freshness: Optional[str] = Query(None),
    saved_only: bool = Query(False),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, workspace_id)
    try:
        store = _get_cluster_store()
        clusters = store.list_clusters(workspace_id=workspace_id, project_id=project_id)
        observations, scores_by_obs, refs_by_score = _load_all(workspace_id, project_id)
    except Exception as exc:
        logger.error("Failed to load opportunities: %s", exc)
        raise HTTPException(status_code=500, detail="Could not load opportunities.")

    bundles_by_id = {b.observation.id: b for b in _to_scored_bundles(observations, scores_by_obs, refs_by_score)}
    obs_by_id = {o.id: o for o in observations}

    cards: list[dict[str, Any]] = []
    for c in clusters:
        if freshness and c.freshness_status != freshness:
            continue
        if saved_only and not c.is_saved:
            continue

        members = store.list_members(c.id)
        sample_evidence = []
        counterexamples = []
        for m in members:
            b = bundles_by_id.get(m.observation_id)
            obs = obs_by_id.get(m.observation_id)
            if not obs:
                continue
            item = {
                "observation_id": obs.id,
                "external_id": obs.external_id,
                "source_type": obs.source_type.value,
                "title": obs.title,
                "published_at": obs.published_at.isoformat() if obs.published_at else None,
                "is_duplicate_content": obs.is_duplicate_content,
                "is_counterevidence": m.is_counterevidence,
                "quotes": [
                    {"dimension": r.dimension.value, "quote_text": r.quote_text}
                    for r in (b.evidence_refs if b else [])
                ],
            }
            if m.is_counterevidence and not obs.is_duplicate_content:
                counterexamples.append(item)
            elif not obs.is_duplicate_content:
                sample_evidence.append(item)

        card = c.model_dump(mode="json")
        card["rank_score"] = compute_cluster_rank_score(c)
        card["sample_evidence"] = sample_evidence
        card["counterexamples"] = counterexamples
        cards.append(card)

    return {"workspace_id": workspace_id, "project_id": project_id, "count": len(cards), "items": cards}


@router.get("/alternatives")
def list_alternatives(
    workspace_id: str = Query("synthetic-demo"),
    project_id: str = Query("design-approvals"),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, workspace_id)
    try:
        store = _get_cluster_store()
        clusters = store.list_clusters(workspace_id=workspace_id, project_id=project_id)
        observations, scores_by_obs, refs_by_score = _load_all(workspace_id, project_id)
    except Exception as exc:
        logger.error("Failed to load alternatives view: %s", exc)
        raise HTTPException(status_code=500, detail="Could not load alternatives view.")

    bundles = _to_scored_bundles(observations, scores_by_obs, refs_by_score)
    items = build_alternatives_summary(clusters, bundles)
    return {"workspace_id": workspace_id, "project_id": project_id, "count": len(items), "items": items}


@router.post("/clusters/rebuild")
def rebuild_clusters(
    body: RebuildRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, body.workspace_id)
    try:
        store = _get_cluster_store()
        existing = {
            c.cluster_key: c
            for c in store.list_clusters(workspace_id=body.workspace_id, project_id=body.project_id)
        }
        observations, scores_by_obs, refs_by_score = _load_all(body.workspace_id, body.project_id)
        bundles = _to_scored_bundles(observations, scores_by_obs, refs_by_score)
        built = build_clusters(
            bundles,
            workspace_id=body.workspace_id,
            project_id=body.project_id,
            existing_clusters=existing,
        )
        saved = [store.upsert_cluster_with_members(c, m) for c, m in built]
    except Exception as exc:
        logger.error("Failed to rebuild clusters: %s", exc)
        raise HTTPException(status_code=500, detail="Could not rebuild clusters.")

    return {
        "workspace_id": body.workspace_id,
        "project_id": body.project_id,
        "clusters_rebuilt": len(saved),
        "cluster_ids": [c.id for c in saved],
    }


@router.post("/clusters/{cluster_id}/save")
def toggle_saved_cluster(
    cluster_id: str,
    body: SaveToggleRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    store = _get_cluster_store()
    existing = store.get_cluster(cluster_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Cluster not found.")
    enforce_workspace_access(auth_user, existing.workspace_id)
    updated = store.set_saved(cluster_id, body.is_saved)
    return updated.model_dump(mode="json")


@router.post("/clusters/merge")
def merge_cluster_endpoint(
    body: MergeClustersRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, body.workspace_id)
    try:
        observations, scores_by_obs, refs_by_score = _load_all(body.workspace_id, body.project_id)
        bundles_by_id = {b.observation.id: b for b in _to_scored_bundles(observations, scores_by_obs, refs_by_score)}
        merged = merge_clusters(
            _get_cluster_store(),
            body.source_cluster_id,
            body.target_cluster_id,
            bundles_by_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return merged.model_dump(mode="json")


@router.post("/clusters/{cluster_id}/split")
def split_cluster_endpoint(
    cluster_id: str,
    body: SplitClusterRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, body.workspace_id)
    try:
        observations, scores_by_obs, refs_by_score = _load_all(body.workspace_id, body.project_id)
        bundles_by_id = {b.observation.id: b for b in _to_scored_bundles(observations, scores_by_obs, refs_by_score)}
        orig, created = split_cluster(
            _get_cluster_store(),
            cluster_id,
            body.observation_ids,
            body.new_issue_statement,
            bundles_by_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"original": orig.model_dump(mode="json"), "created": created.model_dump(mode="json")}


# ── Workspaces, System Health & Retention Purge (Phase 7) ──────────────────

class CreateWorkspaceRequest(BaseModel):
    id: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(min_length=2, max_length=120)


@router.get("/workspaces")
def list_workspaces(
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    if _workspace_store_override is not None:
        items = _workspace_store_override("list", auth_user, None)
        return {"count": len(items), "items": items}
    try:
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL

        client = create_client(SUPABASE_URL, SUPABASE_KEY)
        if auth_user == "admin_key":
            rows = client.table("workspaces").select("*").order("created_at", desc=False).execute().data or []
            return {"count": len(rows), "items": rows}
        memberships = (
            client.table("memberships")
            .select("workspace_id,role")
            .eq("user_id", auth_user)
            .execute()
            .data
            or []
        )
        ws_ids = [m["workspace_id"] for m in memberships]
        if not ws_ids:
            return {"count": 0, "items": []}
        role_map = {m["workspace_id"]: m["role"] for m in memberships}
        ws_rows = client.table("workspaces").select("*").in_("id", ws_ids).execute().data or []
        for row in ws_rows:
            row["role"] = role_map.get(row["id"], "viewer")
        return {"count": len(ws_rows), "items": ws_rows}
    except Exception as exc:
        logger.error("Failed to list workspaces: %s", exc)
        raise HTTPException(status_code=500, detail="Could not list workspaces.")


@router.post("/workspaces")
def create_workspace(
    body: CreateWorkspaceRequest,
    user_id: str = Depends(get_verified_user_id),
) -> dict[str, Any]:
    if _workspace_store_override is not None:
        created = _workspace_store_override("create", user_id, body.model_dump())
        return created
    try:
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL

        client = create_client(SUPABASE_URL, SUPABASE_KEY)
        existing = client.table("workspaces").select("id").eq("id", body.id).limit(1).execute().data
        if existing:
            raise HTTPException(status_code=409, detail=f"Workspace '{body.id}' already exists.")
        ws_row = {"id": body.id, "name": body.name, "owner_user_id": user_id}
        client.table("workspaces").insert(ws_row).execute()
        client.table("memberships").insert(
            {"workspace_id": body.id, "user_id": user_id, "role": "owner"}
        ).execute()
        return {**ws_row, "role": "owner"}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to create workspace: %s", exc)
        raise HTTPException(status_code=500, detail="Could not create workspace.")


@router.get("/projects")
def list_projects(
    workspace_id: str = Query("synthetic-demo"),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, workspace_id)
    if _projects_loader_override is not None:
        items = _projects_loader_override(workspace_id)
        return {"workspace_id": workspace_id, "count": len(items), "items": items}
    try:
        from collections import Counter
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL

        client = create_client(SUPABASE_URL, SUPABASE_KEY)
        obs_rows = (
            client.table("source_observations")
            .select("project_id")
            .eq("workspace_id", workspace_id)
            .execute()
            .data
            or []
        )
        cluster_rows = (
            client.table("problem_clusters")
            .select("project_id")
            .eq("workspace_id", workspace_id)
            .execute()
            .data
            or []
        )
        obs_counts = Counter(r["project_id"] for r in obs_rows if r.get("project_id"))
        cluster_counts = Counter(r["project_id"] for r in cluster_rows if r.get("project_id"))
        topic_pids: set[str] = set()
        try:
            topic_rows = (
                client.table("project_topics")
                .select("project_id")
                .eq("workspace_id", workspace_id)
                .execute()
                .data
                or []
            )
            topic_pids = {r["project_id"] for r in topic_rows if r.get("project_id")}
        except Exception:
            pass
        all_pids = sorted(set(obs_counts.keys()) | set(cluster_counts.keys()) | topic_pids)
        items = [
            {
                "project_id": pid,
                "observations": obs_counts.get(pid, 0),
                "clusters": cluster_counts.get(pid, 0),
            }
            for pid in all_pids
        ]
        return {"workspace_id": workspace_id, "count": len(items), "items": items}
    except Exception as exc:
        logger.error("Failed to list projects: %s", exc)
        raise HTTPException(status_code=500, detail="Could not list projects.")


# ── Dynamic Per-User / Multi-Topic Tracking ────────────────────────────────

class UpsertTopicRequest(BaseModel):
    workspace_id: str = "synthetic-demo"
    project_id: Optional[str] = None
    query: str = Field(min_length=2, max_length=120)
    se_site: str = Field(default="pm", min_length=2, max_length=40)
    hn_tags: str = Field(default="story", min_length=2, max_length=40)
    exact_phrase: bool = True
    target_segment: Optional[str] = Field(default=None, max_length=200)
    target_question: Optional[str] = Field(default=None, max_length=320)
    fetch_limit: int = Field(default=5, ge=1, le=20)
    score_limit: int = Field(default=6, ge=0, le=20)
    enabled: bool = True


class UpdateTopicRequest(BaseModel):
    query: Optional[str] = Field(default=None, min_length=2, max_length=120)
    se_site: Optional[str] = Field(default=None, min_length=2, max_length=40)
    hn_tags: Optional[str] = Field(default=None, min_length=2, max_length=40)
    exact_phrase: Optional[bool] = None
    target_segment: Optional[str] = Field(default=None, max_length=200)
    target_question: Optional[str] = Field(default=None, max_length=320)
    fetch_limit: Optional[int] = Field(default=None, ge=1, le=20)
    score_limit: Optional[int] = Field(default=None, ge=0, le=20)
    enabled: Optional[bool] = None


@router.get("/topics")
def list_topics(
    workspace_id: str = Query("synthetic-demo"),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, workspace_id)
    try:
        items = _get_topic_store().list_topics(workspace_id=workspace_id)
        return {
            "workspace_id": workspace_id,
            "count": len(items),
            "items": [t.model_dump(mode="json") for t in items],
        }
    except Exception as exc:
        logger.error("Failed to list tracked topics: %s", exc)
        raise HTTPException(status_code=500, detail="Could not list tracked topics.")


@router.post("/topics")
def create_or_update_topic(
    body: UpsertTopicRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, body.workspace_id)
    project_id = slugify_project_id(body.project_id or body.query)
    record = ProjectTopicRecord(
        workspace_id=body.workspace_id,
        project_id=project_id,
        query=body.query,
        se_site=body.se_site.lower(),
        hn_tags=body.hn_tags,
        exact_phrase=body.exact_phrase,
        target_segment=body.target_segment,
        target_question=body.target_question,
        fetch_limit=body.fetch_limit,
        score_limit=body.score_limit,
        enabled=body.enabled,
    )
    try:
        saved = _get_topic_store().upsert_topic(record)
        return saved.model_dump(mode="json")
    except Exception as exc:
        logger.error("Failed to save tracked topic: %s", exc)
        raise HTTPException(status_code=500, detail="Could not save tracked topic.")


@router.patch("/topics/{topic_id}")
def update_topic(
    topic_id: str,
    body: UpdateTopicRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    store = _get_topic_store()
    existing = store.get_topic(topic_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Topic not found.")
    enforce_workspace_access(auth_user, existing.workspace_id)
    updates = body.model_dump(exclude_unset=True, exclude_none=True)
    if "se_site" in updates:
        updates["se_site"] = updates["se_site"].lower()
    if not updates:
        return existing.model_dump(mode="json")
    updated = store.update_topic(topic_id, updates)
    return updated.model_dump(mode="json") if updated else existing.model_dump(mode="json")


@router.delete("/topics/{topic_id}")
def delete_topic(
    topic_id: str,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    store = _get_topic_store()
    existing = store.get_topic(topic_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Topic not found.")
    enforce_workspace_access(auth_user, existing.workspace_id)
    deleted = store.delete_topic(topic_id)
    return {"deleted": deleted, "topic_id": topic_id}


@router.post("/topics/{topic_id}/scan")
def scan_single_topic(
    topic_id: str,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    import threading
    from backend.intelligence_scheduler import run_single_topic_refresh

    store = _get_topic_store()
    existing = store.get_topic(topic_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Topic not found.")
    enforce_workspace_access(auth_user, existing.workspace_id)

    thread = threading.Thread(
        target=run_single_topic_refresh,
        kwargs={"topic": existing, "topic_store": store},
        daemon=True,
        name=f"topic-scan-{existing.project_id[:20]}",
    )
    thread.start()
    return {
        "message": f"Scan started for '{existing.query}' ({existing.project_id}).",
        "topic_id": topic_id,
        "project_id": existing.project_id,
    }


@router.get("/health")
def get_intelligence_health(
    workspace_id: str = Query("synthetic-demo"),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, workspace_id)
    if _health_loader_override is not None:
        return _health_loader_override(workspace_id)
    try:
        from collections import Counter
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL

        client = create_client(SUPABASE_URL, SUPABASE_KEY)
        connections = (
            client.table("source_connections")
            .select("source_type,connection_name,enabled,permission_status,cursor,last_successful_run_at,last_status,last_error,backoff_until,updated_at")
            .eq("workspace_id", workspace_id)
            .order("updated_at", desc=True)
            .execute()
            .data
            or []
        )
        runs = (
            client.table("analysis_runs")
            .select("id,model_name,prompt_version,status,claimed_count,scored_count,failed_retryable_count,failed_terminal_count,ungrounded_spans_dropped,prompt_tokens,completion_tokens,started_at,completed_at")
            .eq("workspace_id", workspace_id)
            .order("started_at", desc=True)
            .limit(15)
            .execute()
            .data
            or []
        )
        obs_rows = (
            client.table("source_observations")
            .select("source_type,classification_status,is_duplicate_content")
            .eq("workspace_id", workspace_id)
            .execute()
            .data
            or []
        )
        status_counts = dict(Counter(r["classification_status"] for r in obs_rows))
        source_counts = dict(Counter(r["source_type"] for r in obs_rows))
        duplicate_copies = sum(1 for r in obs_rows if r.get("is_duplicate_content"))
        total_tokens = sum(
            int(r.get("prompt_tokens") or 0) + int(r.get("completion_tokens") or 0)
            for r in runs
        )
        return {
            "workspace_id": workspace_id,
            "observations_total": len(obs_rows),
            "duplicate_copies": duplicate_copies,
            "status_counts": status_counts,
            "source_counts": source_counts,
            "recent_tokens_used": total_tokens,
            "source_connections": connections,
            "analysis_runs": runs,
        }
    except Exception as exc:
        logger.error("Failed to load intelligence health: %s", exc)
        raise HTTPException(status_code=500, detail="Could not load intelligence health.")


@router.post("/retention/purge")
def purge_expired_observations(
    workspace_id: str = Query("synthetic-demo"),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, workspace_id)
    if _purge_fn_override is not None:
        deleted = _purge_fn_override(workspace_id)
        return {"workspace_id": workspace_id, "deleted_expired": deleted}
    try:
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL
        from backend.sources.schema import utc_now

        client = create_client(SUPABASE_URL, SUPABASE_KEY)
        now_iso = utc_now().isoformat()
        resp = (
            client.table("source_observations")
            .delete()
            .eq("workspace_id", workspace_id)
            .lte("expires_at", now_iso)
            .execute()
        )
        return {"workspace_id": workspace_id, "deleted_expired": len(resp.data or [])}
    except Exception as exc:
        logger.error("Failed to purge expired observations: %s", exc)
        raise HTTPException(status_code=500, detail="Could not purge expired observations.")
