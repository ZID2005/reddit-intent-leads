"""Automated zero-cost multi-source refresh job for SignalRadar 2.0.

Fetches new observations from permitted public APIs (Hacker News + Stack Exchange)
using saved incremental cursors, scores queued observations gently with Phase 2
versioned scoring, and rebuilds project problem clusters while preserving saved flags.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from backend.config import (
    GROQ_API_KEY,
    INTELLIGENCE_FETCH_LIMIT,
    INTELLIGENCE_INTERVAL_HOURS,
    INTELLIGENCE_PROJECT_ID,
    INTELLIGENCE_QUERY,
    INTELLIGENCE_SCHEDULER_ENABLED,
    INTELLIGENCE_SCORE_LIMIT,
    INTELLIGENCE_SCORE_MAX_TOKENS,
    INTELLIGENCE_SCORE_SLEEP_SECONDS,
    INTELLIGENCE_SE_SITE,
    INTELLIGENCE_WORKSPACE_ID,
)
from backend.intelligence.cluster_store import ClusterStore, SupabaseClusterStore
from backend.intelligence.clustering import build_clusters
from backend.intelligence.pipeline import run_classification_batch
from backend.intelligence.score_store import ScoreStore, SupabaseScoreStore
from backend.intelligence.scorer_v2 import (
    DEFAULT_MODEL_V2,
    DEFAULT_TARGET_QUESTION,
    DEFAULT_TARGET_SEGMENT,
    PROMPT_VERSION,
    GroqScorerV2,
)
from backend.sources.hn_adapter import HackerNewsAdapter, SourceFetchError
from backend.sources.observation_store import ObservationStore, SupabaseObservationStore
from backend.sources.schema import (
    ConnectionStatus,
    SourceConnectionState,
    SourceType,
    utc_now,
)
from backend.sources.stackexchange_adapter import StackExchangeAdapter

logger = logging.getLogger(__name__)

_RUN_LOCK = threading.Lock()


class IntelligenceSchedulerState:
    """Thread-safe in-memory state for the SignalRadar 2.0 refresh job."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.enabled: bool = INTELLIGENCE_SCHEDULER_ENABLED
        self.interval_hours: int = INTELLIGENCE_INTERVAL_HOURS
        self.workspace_id: str = INTELLIGENCE_WORKSPACE_ID
        self.project_id: str = INTELLIGENCE_PROJECT_ID
        self.query: str = INTELLIGENCE_QUERY
        self.se_site: str = INTELLIGENCE_SE_SITE
        self.status: str = "idle"  # idle | running | error
        self.last_run_at: str | None = None
        self.next_run_at: str | None = None
        self.last_status: str | None = None  # ok | partial | error
        self.last_hn_inserted: int = 0
        self.last_se_inserted: int = 0
        self.last_scored: int = 0
        self.last_failed_retryable: int = 0
        self.last_clusters_rebuilt: int = 0
        self.last_error: str | None = None

    def set(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self, k, v)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "status": self.status,
                "interval_hours": self.interval_hours,
                "workspace_id": self.workspace_id,
                "project_id": self.project_id,
                "query": self.query,
                "se_site": self.se_site,
                "last_run_at": self.last_run_at,
                "next_run_at": self.next_run_at,
                "last_status": self.last_status,
                "last_hn_inserted": self.last_hn_inserted,
                "last_se_inserted": self.last_se_inserted,
                "last_scored": self.last_scored,
                "last_failed_retryable": self.last_failed_retryable,
                "last_clusters_rebuilt": self.last_clusters_rebuilt,
                "last_error": self.last_error,
            }


INTELLIGENCE_STATE = IntelligenceSchedulerState()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ingest_adapter(
    adapter: Any,
    source_type: SourceType,
    obs_store: ObservationStore,
    *,
    workspace_id: str,
    project_id: str,
    limit: int,
) -> tuple[int, str | None]:
    existing_state = obs_store.get_connection_state(
        workspace_id=workspace_id,
        project_id=project_id,
        source_type=source_type.value,
        connection_name=adapter.connection_name,
    )
    cursor = existing_state.cursor if existing_state else None
    try:
        observations, next_cursor, parse_errors = adapter.collect(
            workspace_id=workspace_id,
            project_id=project_id,
            cursor=cursor,
            limit=limit,
        )
    except SourceFetchError as exc:
        obs_store.upsert_connection_state(
            SourceConnectionState(
                workspace_id=workspace_id,
                project_id=project_id,
                source_type=source_type,
                connection_name=adapter.connection_name,
                enabled=True,
                permission_status=adapter.permission_status,
                cursor=cursor,
                last_status=exc.connection_status,
                last_error=str(exc),
            )
        )
        return 0, f"{source_type.value}: {exc}"
    except Exception as exc:
        obs_store.upsert_connection_state(
            SourceConnectionState(
                workspace_id=workspace_id,
                project_id=project_id,
                source_type=source_type,
                connection_name=adapter.connection_name,
                enabled=True,
                permission_status=adapter.permission_status,
                cursor=cursor,
                last_status=ConnectionStatus.ERROR,
                last_error=str(exc)[:200],
            )
        )
        return 0, f"{source_type.value}: {type(exc).__name__}"

    report = obs_store.ingest_observations(
        observations,
        source_type=source_type.value,
        connection_name=adapter.connection_name,
        next_cursor=next_cursor,
        initial_errors=parse_errors,
    )
    obs_store.upsert_connection_state(
        SourceConnectionState(
            workspace_id=workspace_id,
            project_id=project_id,
            source_type=source_type,
            connection_name=adapter.connection_name,
            enabled=True,
            permission_status=adapter.permission_status,
            cursor=next_cursor,
            last_successful_run_at=utc_now(),
            last_status=ConnectionStatus.OK,
        )
    )
    return int(report.inserted), None


def run_intelligence_refresh(
    *,
    workspace_id: str | None = None,
    project_id: str | None = None,
    query: str | None = None,
    se_site: str | None = None,
    fetch_limit: int = INTELLIGENCE_FETCH_LIMIT,
    score_limit: int = INTELLIGENCE_SCORE_LIMIT,
    max_tokens: int = INTELLIGENCE_SCORE_MAX_TOKENS,
    sleep_seconds: float = INTELLIGENCE_SCORE_SLEEP_SECONDS,
    obs_store: ObservationStore | None = None,
    score_store: ScoreStore | None = None,
    cluster_store: ClusterStore | None = None,
    hn_adapter: Any | None = None,
    se_adapter: Any | None = None,
    scorer_fn: Callable[[Any, str], Any] | None = None,
    bundle_loader: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """Run one safe, cursor-aware HN + Stack Exchange -> score -> cluster cycle."""
    if not _RUN_LOCK.acquire(blocking=False):
        logger.warning("Intelligence refresh already running — skipping trigger.")
        return {"skipped": True}

    ws = workspace_id or INTELLIGENCE_STATE.workspace_id
    proj = project_id or INTELLIGENCE_STATE.project_id
    q = query or INTELLIGENCE_STATE.query
    site = se_site or INTELLIGENCE_STATE.se_site
    next_iso = (datetime.now(timezone.utc) + timedelta(hours=INTELLIGENCE_STATE.interval_hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    INTELLIGENCE_STATE.set(status="running", last_error=None)
    errors: list[str] = []
    hn_inserted = 0
    se_inserted = 0
    scored = 0
    failed_retryable = 0
    clusters_rebuilt = 0

    try:
        o_store = obs_store or SupabaseObservationStore()
        s_store = score_store or SupabaseScoreStore()
        c_store = cluster_store or SupabaseClusterStore()

        # 1. Fetch Hacker News (exact-phrase stories, free public Algolia API)
        hn = hn_adapter or HackerNewsAdapter(
            q,
            tags="story",
            hits_per_page=fetch_limit,
            exact_phrase=True,
            topic=proj,
        )
        hn_inserted, hn_err = _ingest_adapter(
            hn, SourceType.HACKER_NEWS, o_store, workspace_id=ws, project_id=proj, limit=fetch_limit
        )
        if hn_err:
            errors.append(hn_err)

        # 2. Fetch Stack Exchange (free public v2.3 API)
        se = se_adapter or StackExchangeAdapter(
            q,
            site=site,
            page_size=fetch_limit,
            topic=proj,
        )
        se_inserted, se_err = _ingest_adapter(
            se, SourceType.STACK_EXCHANGE, o_store, workspace_id=ws, project_id=proj, limit=fetch_limit
        )
        if se_err:
            errors.append(se_err)

        # 3. Gentle Phase 2 scoring (respects Retry-After and token budget)
        if score_limit > 0:
            if scorer_fn is None:
                api_key = os.getenv("LLM_API_KEY", "").strip() or GROQ_API_KEY
                scorer = GroqScorerV2(api_key, model_name=DEFAULT_MODEL_V2, prompt_version=PROMPT_VERSION)

                def _default_scorer(obs: Any, run_id: str) -> Any:
                    return scorer.score_observation(
                        obs,
                        analysis_run_id=run_id,
                        target_segment=DEFAULT_TARGET_SEGMENT,
                        target_question=DEFAULT_TARGET_QUESTION,
                    )

                active_scorer = _default_scorer
            else:
                active_scorer = scorer_fn

            run = run_classification_batch(
                o_store,
                s_store,
                active_scorer,
                workspace_id=ws,
                project_id=proj,
                model_name=DEFAULT_MODEL_V2,
                prompt_version=PROMPT_VERSION,
                target_segment=DEFAULT_TARGET_SEGMENT,
                target_question=DEFAULT_TARGET_QUESTION,
                limit=score_limit,
                max_total_tokens=max_tokens,
                sleep_seconds=sleep_seconds,
            )
            scored = int(run.scored_count)
            failed_retryable = int(run.failed_retryable_count)
            if run.error_summary:
                errors.append(f"scoring: {run.error_summary}")

        # 4. Rebuild clusters (preserves is_saved on existing cluster keys)
        try:
            if bundle_loader is not None:
                observations, scores_by_obs, refs_by_score = bundle_loader(ws, proj)
                from backend.intelligence_router import _to_scored_bundles

                bundles = _to_scored_bundles(observations, scores_by_obs, refs_by_score)
            else:
                from backend.intelligence_router import _load_all, _to_scored_bundles

                observations, scores_by_obs, refs_by_score = _load_all(ws, proj)
                bundles = _to_scored_bundles(observations, scores_by_obs, refs_by_score)

            if bundles:
                existing = {
                    c.cluster_key: c
                    for c in c_store.list_clusters(workspace_id=ws, project_id=proj)
                }
                built = build_clusters(
                    bundles,
                    workspace_id=ws,
                    project_id=proj,
                    existing_clusters=existing,
                )
                saved = [c_store.upsert_cluster_with_members(c, m) for c, m in built]
                clusters_rebuilt = len(saved)
        except Exception as exc:
            logger.error("Intelligence cluster rebuild failed: %s", exc)
            errors.append(f"clustering: {type(exc).__name__}")

        final_status = "ok" if not errors else "partial"
        err_msg = "; ".join(errors[:4]) if errors else None
        INTELLIGENCE_STATE.set(
            status="idle",
            last_run_at=_now_iso(),
            next_run_at=next_iso,
            last_status=final_status,
            last_hn_inserted=hn_inserted,
            last_se_inserted=se_inserted,
            last_scored=scored,
            last_failed_retryable=failed_retryable,
            last_clusters_rebuilt=clusters_rebuilt,
            last_error=err_msg,
        )
        return {
            "status": final_status,
            "workspace_id": ws,
            "project_id": proj,
            "hn_inserted": hn_inserted,
            "se_inserted": se_inserted,
            "scored": scored,
            "failed_retryable": failed_retryable,
            "clusters_rebuilt": clusters_rebuilt,
            "errors": errors,
        }
    except Exception as exc:
        logger.exception("Intelligence refresh job crashed: %s", exc)
        INTELLIGENCE_STATE.set(
            status="error",
            last_run_at=_now_iso(),
            next_run_at=next_iso,
            last_status="error",
            last_error=str(exc)[:240],
        )
        return {"status": "error", "error": str(exc)[:240]}
    finally:
        _RUN_LOCK.release()
