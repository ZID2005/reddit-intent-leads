"""Automated zero-cost multi-source, multi-topic refresh job for SignalRadar 2.0.

Loops through all enabled per-workspace/per-user `project_topics` stored in Supabase
(falling back cleanly to `.env` defaults if no topics exist yet). Each topic keeps
its own incremental cursor, target segment/question, and isolated problem clusters.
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
from backend.intelligence.topic_store import ProjectTopicRecord, SupabaseTopicStore, TopicStore
from backend.notifications.telegram_service import (
    NotificationStore,
    SupabaseNotificationStore,
    TelegramDeliveryClient,
    auto_enqueue_and_dispatch_cluster_alerts,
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
        self.last_topics_scanned: int = 0
        self.last_hn_inserted: int = 0
        self.last_se_inserted: int = 0
        self.last_scored: int = 0
        self.last_failed_retryable: int = 0
        self.last_clusters_rebuilt: int = 0
        self.last_alerts_sent: int = 0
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
                "last_topics_scanned": self.last_topics_scanned,
                "last_hn_inserted": self.last_hn_inserted,
                "last_se_inserted": self.last_se_inserted,
                "last_scored": self.last_scored,
                "last_failed_retryable": self.last_failed_retryable,
                "last_clusters_rebuilt": self.last_clusters_rebuilt,
                "last_alerts_sent": self.last_alerts_sent,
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


def _run_one_target(
    *,
    workspace_id: str,
    project_id: str,
    query: str,
    se_site: str,
    hn_tags: str = "story",
    exact_phrase: bool = True,
    target_segment: str | None = None,
    target_question: str | None = None,
    fetch_limit: int = INTELLIGENCE_FETCH_LIMIT,
    score_limit: int = INTELLIGENCE_SCORE_LIMIT,
    max_tokens: int = INTELLIGENCE_SCORE_MAX_TOKENS,
    sleep_seconds: float = INTELLIGENCE_SCORE_SLEEP_SECONDS,
    o_store: ObservationStore,
    s_store: ScoreStore,
    c_store: ClusterStore,
    hn_adapter: Any | None = None,
    se_adapter: Any | None = None,
    scorer_fn: Callable[[Any, str], Any] | None = None,
    bundle_loader: Callable[[str, str], Any] | None = None,
    notif_store: NotificationStore | None = None,
    telegram_client: TelegramDeliveryClient | None = None,
) -> dict[str, Any]:
    errors: list[str] = []
    segment = target_segment or DEFAULT_TARGET_SEGMENT
    question = target_question or (
        f"What recurring workflow bottlenecks, tool gaps, or active buying needs exist around {query}?"
    )

    hn = hn_adapter or HackerNewsAdapter(
        query,
        tags=hn_tags,
        hits_per_page=fetch_limit,
        exact_phrase=exact_phrase,
        topic=project_id,
    )
    hn_inserted, hn_err = _ingest_adapter(
        hn, SourceType.HACKER_NEWS, o_store, workspace_id=workspace_id, project_id=project_id, limit=fetch_limit
    )
    if hn_err:
        errors.append(hn_err)

    se = se_adapter or StackExchangeAdapter(
        query,
        site=se_site,
        page_size=fetch_limit,
        topic=project_id,
    )
    se_inserted, se_err = _ingest_adapter(
        se, SourceType.STACK_EXCHANGE, o_store, workspace_id=workspace_id, project_id=project_id, limit=fetch_limit
    )
    if se_err:
        errors.append(se_err)

    scored = 0
    failed_retryable = 0
    if score_limit > 0:
        if scorer_fn is None:
            api_key = os.getenv("LLM_API_KEY", "").strip() or GROQ_API_KEY
            scorer = GroqScorerV2(api_key, model_name=DEFAULT_MODEL_V2, prompt_version=PROMPT_VERSION)

            def _default_scorer(obs: Any, run_id: str) -> Any:
                return scorer.score_observation(
                    obs,
                    analysis_run_id=run_id,
                    target_segment=segment,
                    target_question=question,
                )

            active_scorer = _default_scorer
        else:
            active_scorer = scorer_fn

        run = run_classification_batch(
            o_store,
            s_store,
            active_scorer,
            workspace_id=workspace_id,
            project_id=project_id,
            model_name=DEFAULT_MODEL_V2,
            prompt_version=PROMPT_VERSION,
            target_segment=segment,
            target_question=question,
            limit=score_limit,
            max_total_tokens=max_tokens,
            sleep_seconds=sleep_seconds,
        )
        scored = int(run.scored_count)
        failed_retryable = int(run.failed_retryable_count)
        if run.error_summary:
            errors.append(f"scoring: {run.error_summary}")

    clusters_rebuilt = 0
    saved: list[Any] = []
    try:
        if bundle_loader is not None:
            observations, scores_by_obs, refs_by_score = bundle_loader(workspace_id, project_id)
            from backend.intelligence_router import _to_scored_bundles

            bundles = _to_scored_bundles(observations, scores_by_obs, refs_by_score)
        else:
            from backend.intelligence_router import _load_all, _to_scored_bundles

            observations, scores_by_obs, refs_by_score = _load_all(workspace_id, project_id)
            bundles = _to_scored_bundles(observations, scores_by_obs, refs_by_score)

        if bundles:
            existing = {
                c.cluster_key: c
                for c in c_store.list_clusters(workspace_id=workspace_id, project_id=project_id)
            }
            built = build_clusters(
                bundles,
                workspace_id=workspace_id,
                project_id=project_id,
                project_label=query,
                existing_clusters=existing,
            )
            saved = [c_store.upsert_cluster_with_members(c, m) for c, m in built]
            clusters_rebuilt = len(saved)
    except Exception as exc:
        logger.error("Intelligence cluster rebuild failed for %s/%s: %s", workspace_id, project_id, exc)
        errors.append(f"clustering: {type(exc).__name__}")
        saved = []

    alerts_sent = 0
    if saved and (notif_store is not None or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()):
        try:
            active_nstore = notif_store or SupabaseNotificationStore()
            active_tg = telegram_client or TelegramDeliveryClient()
            alert_stats = auto_enqueue_and_dispatch_cluster_alerts(
                saved,
                workspace_id=workspace_id,
                notif_store=active_nstore,
                telegram_client=active_tg,
            )
            alerts_sent = int(alert_stats.get("sent", 0))
        except Exception as exc:
            logger.warning("Auto-alert dispatch skipped for %s/%s: %s", workspace_id, project_id, exc)

    return {
        "workspace_id": workspace_id,
        "project_id": project_id,
        "query": query,
        "status": "ok" if not errors else "partial",
        "hn_inserted": hn_inserted,
        "se_inserted": se_inserted,
        "scored": scored,
        "failed_retryable": failed_retryable,
        "clusters_rebuilt": clusters_rebuilt,
        "alerts_sent": alerts_sent,
        "errors": errors,
    }


def run_single_topic_refresh(
    topic: ProjectTopicRecord,
    *,
    topic_store: TopicStore | None = None,
    obs_store: ObservationStore | None = None,
    score_store: ScoreStore | None = None,
    cluster_store: ClusterStore | None = None,
    hn_adapter: Any | None = None,
    se_adapter: Any | None = None,
    scorer_fn: Callable[[Any, str], Any] | None = None,
    bundle_loader: Callable[[str, str], Any] | None = None,
    notif_store: NotificationStore | None = None,
    telegram_client: TelegramDeliveryClient | None = None,
    sleep_seconds: float = INTELLIGENCE_SCORE_SLEEP_SECONDS,
    max_tokens: int = INTELLIGENCE_SCORE_MAX_TOKENS,
) -> dict[str, Any]:
    """Run an immediate scan strictly for one user-configured topic."""
    if not _RUN_LOCK.acquire(blocking=False):
        return {"skipped": True, "topic_id": topic.id}
    INTELLIGENCE_STATE.set(status="running", last_error=None)
    t_store = topic_store or SupabaseTopicStore()
    try:
        res = _run_one_target(
            workspace_id=topic.workspace_id,
            project_id=topic.project_id,
            query=topic.query,
            se_site=topic.se_site,
            hn_tags=topic.hn_tags,
            exact_phrase=topic.exact_phrase,
            target_segment=topic.target_segment,
            target_question=topic.target_question,
            fetch_limit=topic.fetch_limit,
            score_limit=topic.score_limit,
            max_tokens=max_tokens,
            sleep_seconds=sleep_seconds,
            o_store=obs_store or SupabaseObservationStore(),
            s_store=score_store or SupabaseScoreStore(),
            c_store=cluster_store or SupabaseClusterStore(),
            hn_adapter=hn_adapter,
            se_adapter=se_adapter,
            scorer_fn=scorer_fn,
            bundle_loader=bundle_loader,
            notif_store=notif_store,
            telegram_client=telegram_client,
        )
        err_msg = "; ".join(res["errors"][:3]) if res["errors"] else None
        try:
            t_store.update_topic(
                topic.id,
                {
                    "last_scanned_at": utc_now(),
                    "last_status": res["status"],
                    "last_error": err_msg,
                },
            )
        except Exception as exc:
            logger.warning("Could not persist topic scan status: %s", exc)
        INTELLIGENCE_STATE.set(
            status="idle",
            last_run_at=_now_iso(),
            last_status=res["status"],
            last_topics_scanned=1,
            last_hn_inserted=res["hn_inserted"],
            last_se_inserted=res["se_inserted"],
            last_scored=res["scored"],
            last_failed_retryable=res["failed_retryable"],
            last_clusters_rebuilt=res["clusters_rebuilt"],
            last_alerts_sent=int(res.get("alerts_sent", 0)),
            last_error=err_msg,
        )
        return res
    finally:
        _RUN_LOCK.release()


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
    topic_store: TopicStore | None = None,
    hn_adapter: Any | None = None,
    se_adapter: Any | None = None,
    scorer_fn: Callable[[Any, str], Any] | None = None,
    bundle_loader: Callable[[str, str], Any] | None = None,
    notif_store: NotificationStore | None = None,
    telegram_client: TelegramDeliveryClient | None = None,
) -> dict[str, Any]:
    """Run cursor-aware HN + SE -> score -> cluster across all enabled topics.

    If explicit `query` or adapters are supplied, runs that single target directly
    (keeps backwards compatibility with manual overrides and unit tests).
    """
    if not _RUN_LOCK.acquire(blocking=False):
        logger.warning("Intelligence refresh already running — skipping trigger.")
        return {"skipped": True}

    next_iso = (datetime.now(timezone.utc) + timedelta(hours=INTELLIGENCE_STATE.interval_hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    INTELLIGENCE_STATE.set(status="running", last_error=None)

    try:
        o_store = obs_store or SupabaseObservationStore()
        s_store = score_store or SupabaseScoreStore()
        c_store = cluster_store or SupabaseClusterStore()

        # Single explicit override mode
        if query or hn_adapter is not None or se_adapter is not None:
            res = _run_one_target(
                workspace_id=workspace_id or INTELLIGENCE_STATE.workspace_id,
                project_id=project_id or INTELLIGENCE_STATE.project_id,
                query=query or INTELLIGENCE_STATE.query,
                se_site=se_site or INTELLIGENCE_STATE.se_site,
                fetch_limit=fetch_limit,
                score_limit=score_limit,
                max_tokens=max_tokens,
                sleep_seconds=sleep_seconds,
                o_store=o_store,
                s_store=s_store,
                c_store=c_store,
                hn_adapter=hn_adapter,
                se_adapter=se_adapter,
                scorer_fn=scorer_fn,
                bundle_loader=bundle_loader,
                notif_store=notif_store,
                telegram_client=telegram_client,
            )
            err_msg = "; ".join(res["errors"][:4]) if res["errors"] else None
            INTELLIGENCE_STATE.set(
                status="idle",
                last_run_at=_now_iso(),
                next_run_at=next_iso,
                last_status=res["status"],
                last_topics_scanned=1,
                last_hn_inserted=res["hn_inserted"],
                last_se_inserted=res["se_inserted"],
                last_scored=res["scored"],
                last_failed_retryable=res["failed_retryable"],
                last_clusters_rebuilt=res["clusters_rebuilt"],
                last_error=err_msg,
            )
            return res

        # Multi-tenant dynamic topics mode
        t_store: TopicStore | None = topic_store
        if t_store is None:
            try:
                t_store = SupabaseTopicStore()
            except Exception:
                t_store = None

        topics: list[ProjectTopicRecord] = []
        if t_store is not None:
            try:
                topics = t_store.list_topics(workspace_id=workspace_id, enabled_only=True)
            except Exception as exc:
                logger.warning("Could not load project_topics (falling back to .env default): %s", exc)

        if not topics:
            res = _run_one_target(
                workspace_id=workspace_id or INTELLIGENCE_STATE.workspace_id,
                project_id=project_id or INTELLIGENCE_STATE.project_id,
                query=INTELLIGENCE_STATE.query,
                se_site=INTELLIGENCE_STATE.se_site,
                fetch_limit=fetch_limit,
                score_limit=score_limit,
                max_tokens=max_tokens,
                sleep_seconds=sleep_seconds,
                o_store=o_store,
                s_store=s_store,
                c_store=c_store,
                scorer_fn=scorer_fn,
                bundle_loader=bundle_loader,
                notif_store=notif_store,
                telegram_client=telegram_client,
            )
            err_msg = "; ".join(res["errors"][:4]) if res["errors"] else None
            INTELLIGENCE_STATE.set(
                status="idle",
                last_run_at=_now_iso(),
                next_run_at=next_iso,
                last_status=res["status"],
                last_topics_scanned=1,
                last_hn_inserted=res["hn_inserted"],
                last_se_inserted=res["se_inserted"],
                last_scored=res["scored"],
                last_failed_retryable=res["failed_retryable"],
                last_clusters_rebuilt=res["clusters_rebuilt"],
                last_error=err_msg,
            )
            return res

        totals = {
            "topics_scanned": 0,
            "hn_inserted": 0,
            "se_inserted": 0,
            "scored": 0,
            "failed_retryable": 0,
            "clusters_rebuilt": 0,
            "alerts_sent": 0,
            "errors": [],
        }
        for topic in topics:
            res = _run_one_target(
                workspace_id=topic.workspace_id,
                project_id=topic.project_id,
                query=topic.query,
                se_site=topic.se_site,
                hn_tags=topic.hn_tags,
                exact_phrase=topic.exact_phrase,
                target_segment=topic.target_segment,
                target_question=topic.target_question,
                fetch_limit=topic.fetch_limit,
                score_limit=topic.score_limit,
                max_tokens=max_tokens,
                sleep_seconds=sleep_seconds,
                o_store=o_store,
                s_store=s_store,
                c_store=c_store,
                scorer_fn=scorer_fn,
                bundle_loader=bundle_loader,
                notif_store=notif_store,
                telegram_client=telegram_client,
            )
            totals["topics_scanned"] += 1
            totals["hn_inserted"] += res["hn_inserted"]
            totals["se_inserted"] += res["se_inserted"]
            totals["scored"] += res["scored"]
            totals["failed_retryable"] += res["failed_retryable"]
            totals["clusters_rebuilt"] += res["clusters_rebuilt"]
            totals["alerts_sent"] += int(res.get("alerts_sent", 0))
            totals["errors"].extend(res["errors"])
            if t_store is not None:
                try:
                    t_store.update_topic(
                        topic.id,
                        {
                            "last_scanned_at": utc_now(),
                            "last_status": res["status"],
                            "last_error": "; ".join(res["errors"][:3]) if res["errors"] else None,
                        },
                    )
                except Exception as exc:
                    logger.warning("Could not persist status for topic %s: %s", topic.id, exc)

        final_status = "ok" if not totals["errors"] else "partial"
        err_msg = "; ".join(totals["errors"][:4]) if totals["errors"] else None
        INTELLIGENCE_STATE.set(
            status="idle",
            last_run_at=_now_iso(),
            next_run_at=next_iso,
            last_status=final_status,
            last_topics_scanned=totals["topics_scanned"],
            last_hn_inserted=totals["hn_inserted"],
            last_se_inserted=totals["se_inserted"],
            last_scored=totals["scored"],
            last_failed_retryable=totals["failed_retryable"],
            last_clusters_rebuilt=totals["clusters_rebuilt"],
            last_alerts_sent=totals["alerts_sent"],
            last_error=err_msg,
        )
        return {"status": final_status, **totals}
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
