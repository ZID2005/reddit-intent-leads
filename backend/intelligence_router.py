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

from backend.auth_deps import enforce_workspace_access, require_admin_or_verified_user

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
from backend.sources.schema import CanonicalObservation

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/intelligence", tags=["Intelligence v2"])

# Injectable store/loader hooks so tests run 100% offline with InMemory stores.
_cluster_store_override: ClusterStore | None = None
_bundle_loader_override: Any | None = None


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
