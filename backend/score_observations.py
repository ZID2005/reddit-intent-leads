"""CLI runner for Phase 2 versioned scoring over queued `source_observations`.

Usage:
    python -m backend.score_observations --store supabase --workspace synthetic-demo --project design-approvals --limit 10
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Sequence

from backend.config import GROQ_API_KEY
from backend.intelligence.pipeline import run_classification_batch
from backend.intelligence.score_store import SupabaseScoreStore
from backend.intelligence.scorer_v2 import (
    DEFAULT_MODEL_V2,
    DEFAULT_TARGET_QUESTION,
    DEFAULT_TARGET_SEGMENT,
    PROMPT_VERSION,
    GroqScorerV2,
)
from backend.sources.observation_store import SupabaseObservationStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run versioned Phase 2 scoring over queued source observations.",
    )
    parser.add_argument("--workspace", default="synthetic-demo")
    parser.add_argument("--project", default="design-approvals")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--max-tokens", type=int, default=20000)
    parser.add_argument("--model", default=DEFAULT_MODEL_V2)
    parser.add_argument("--api-url", default=None, help="Optional OpenAI-compatible base/full URL (default: Groq).")
    parser.add_argument("--prompt-version", default=PROMPT_VERSION)
    parser.add_argument("--segment", default=DEFAULT_TARGET_SEGMENT)
    parser.add_argument("--question", default=DEFAULT_TARGET_QUESTION)
    parser.add_argument("--sleep", type=float, default=0.5)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    obs_store = SupabaseObservationStore()
    score_store = SupabaseScoreStore()
    api_key = os.getenv("LLM_API_KEY", "").strip() or GROQ_API_KEY
    scorer = GroqScorerV2(
        api_key,
        model_name=args.model,
        prompt_version=args.prompt_version,
        api_url=args.api_url,
    )
    run = run_classification_batch(
        obs_store,
        score_store,
        lambda obs, run_id: scorer.score_observation(
            obs,
            analysis_run_id=run_id,
            target_segment=args.segment,
            target_question=args.question,
        ),
        workspace_id=args.workspace,
        project_id=args.project,
        model_name=args.model,
        prompt_version=args.prompt_version,
        target_segment=args.segment,
        target_question=args.question,
        limit=args.limit,
        max_total_tokens=args.max_tokens,
        sleep_seconds=args.sleep,
    )
    print(json.dumps(run.to_db_row(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
