"""Replayable Phase 2 classification batch runner with budget & retry control."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Callable

from backend.intelligence.schema import (
    AnalysisRunRecord,
    AnalysisRunStatus,
    RetryableScoringError,
    TerminalScoringError,
)
from backend.intelligence.score_store import ScoreStore
from backend.intelligence.scorer_v2 import (
    DEFAULT_MODEL_V2,
    DEFAULT_TARGET_QUESTION,
    DEFAULT_TARGET_SEGMENT,
    PROMPT_VERSION,
    ScoringResult,
)
from backend.sources.observation_store import ObservationStore
from backend.sources.schema import CanonicalObservation, ClassificationStatus, utc_now

logger = logging.getLogger(__name__)

ScorerFn = Callable[[CanonicalObservation, str], ScoringResult]


def run_classification_batch(
    obs_store: ObservationStore,
    score_store: ScoreStore,
    scorer_fn: ScorerFn,
    *,
    workspace_id: str = "default",
    project_id: str = "default",
    model_name: str = DEFAULT_MODEL_V2,
    prompt_version: str = PROMPT_VERSION,
    target_segment: str = DEFAULT_TARGET_SEGMENT,
    target_question: str = DEFAULT_TARGET_QUESTION,
    limit: int = 20,
    max_total_tokens: int = 25000,
    max_attempts: int = 3,
    base_backoff_seconds: int = 30,
    sleep_seconds: float = 0.0,
    now: datetime | None = None,
) -> AnalysisRunRecord:
    """Claim queued/retry-due observations, score them, and persist versioned results.

    Guarantees:
      * Failures never become zero-intent `discussion` records.
      * Token budget stops claiming further observations cleanly (`budget_stopped`).
      * Exact duplicate score versions are skipped idempotently.
    """
    ref_time = now or utc_now()
    run = AnalysisRunRecord(
        workspace_id=workspace_id,
        project_id=project_id,
        model_name=model_name,
        prompt_version=prompt_version,
        target_segment=target_segment,
        target_question=target_question,
        started_at=ref_time,
    )
    run = score_store.create_run(run)

    claimable = obs_store.list_claimable_for_classification(
        workspace_id=workspace_id,
        limit=max(0, limit),
        now=ref_time,
    )

    budget_stopped = False
    errors_seen: list[str] = []

    for obs in claimable:
        used_tokens = run.prompt_tokens + run.completion_tokens
        if max_total_tokens > 0 and used_tokens >= max_total_tokens:
            budget_stopped = True
            logger.info(
                "Analysis run %s hit token budget (%d/%d); leaving remaining queued.",
                run.id,
                used_tokens,
                max_total_tokens,
            )
            break

        obs_store.transition_status(obs.id, ClassificationStatus.PROCESSING, now=ref_time)
        run.claimed_count += 1

        try:
            result = scorer_fn(obs, run.id)
        except RetryableScoringError as exc:
            updated = obs_store.transition_status(
                obs.id,
                ClassificationStatus.FAILED_RETRYABLE,
                error_message=str(exc),
                max_attempts=max_attempts,
                base_backoff_seconds=base_backoff_seconds,
                now=ref_time,
            )
            if updated.classification_status == ClassificationStatus.FAILED_TERMINAL:
                run.failed_terminal_count += 1
            else:
                run.failed_retryable_count += 1
            errors_seen.append(f"{obs.external_id}: {exc}")
            if sleep_seconds > 0 or exc.retry_after_seconds:
                wait_s = min(max(float(exc.retry_after_seconds or 0) + 1.0, sleep_seconds), 30.0)
                if wait_s > 0:
                    time.sleep(wait_s)
            continue
        except TerminalScoringError as exc:
            obs_store.transition_status(
                obs.id,
                ClassificationStatus.FAILED_TERMINAL,
                error_message=str(exc),
                max_attempts=max_attempts,
                now=ref_time,
            )
            run.failed_terminal_count += 1
            errors_seen.append(f"{obs.external_id}: {exc}")
            continue
        except Exception as exc:
            # Unexpected exceptions remain retryable rather than silently disappearing.
            updated = obs_store.transition_status(
                obs.id,
                ClassificationStatus.FAILED_RETRYABLE,
                error_message=f"unexpected:{type(exc).__name__}",
                max_attempts=max_attempts,
                base_backoff_seconds=base_backoff_seconds,
                now=ref_time,
            )
            if updated.classification_status == ClassificationStatus.FAILED_TERMINAL:
                run.failed_terminal_count += 1
            else:
                run.failed_retryable_count += 1
            errors_seen.append(f"{obs.external_id}: {type(exc).__name__}")
            continue

        score_store.save_score_with_evidence(result.score, result.evidence_refs)
        obs_store.transition_status(obs.id, ClassificationStatus.SCORED, now=ref_time)

        run.scored_count += 1
        run.ungrounded_spans_dropped += result.score.ungrounded_count
        run.prompt_tokens += result.prompt_tokens
        run.completion_tokens += result.completion_tokens

        if sleep_seconds > 0:
            time.sleep(sleep_seconds)

    if budget_stopped:
        run.status = AnalysisRunStatus.BUDGET_STOPPED
    elif run.claimed_count == 0 or (run.failed_retryable_count == 0 and run.failed_terminal_count == 0):
        run.status = AnalysisRunStatus.COMPLETED
    elif run.scored_count > 0:
        run.status = AnalysisRunStatus.PARTIAL
    else:
        run.status = AnalysisRunStatus.FAILED

    if errors_seen:
        run.error_summary = "; ".join(errors_seen[:5])
    run.completed_at = now or utc_now()
    return score_store.update_run(run)
