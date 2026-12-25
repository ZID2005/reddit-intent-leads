"""Replayable CLI entry point for fetching live free Stack Exchange questions.

Usage:
    python -m backend.import_stackexchange --query "client approval" --site pm --limit 5 --store memory
    python -m backend.import_stackexchange --query "workflow" --site softwarerecs --limit 5 --store supabase --workspace synthetic-demo --project design-approvals
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from backend.sources.hn_adapter import SourceFetchError
from backend.sources.observation_store import (
    InMemoryObservationStore,
    ObservationStore,
    SupabaseObservationStore,
)
from backend.sources.schema import (
    ConnectionStatus,
    SourceConnectionState,
    SourceType,
    utc_now,
)
from backend.sources.stackexchange_adapter import StackExchangeAdapter


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch zero-cost live observations from the official Stack Exchange API.",
    )
    parser.add_argument("--query", required=True, help="Search query string.")
    parser.add_argument("--site", default="pm", help="Stack Exchange site (e.g. pm, softwarerecs, startups, softwareengineering).")
    parser.add_argument("--limit", type=int, default=5, help="Max items to fetch (1..50).")
    parser.add_argument("--store", choices=("memory", "supabase"), default="memory")
    parser.add_argument("--workspace", default="synthetic-demo")
    parser.add_argument("--project", default="design-approvals")
    parser.add_argument("--topic", default=None)
    parser.add_argument("--segment-hint", default=None)
    parser.add_argument("--ignore-cursor", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store: ObservationStore = (
        SupabaseObservationStore() if args.store == "supabase" else InMemoryObservationStore()
    )
    adapter = StackExchangeAdapter(
        args.query,
        site=args.site,
        topic=args.topic,
        segment_hint=args.segment_hint,
        page_size=args.limit,
    )

    cursor = None
    if not args.ignore_cursor:
        existing_state = store.get_connection_state(
            workspace_id=args.workspace,
            project_id=args.project,
            source_type=SourceType.STACK_EXCHANGE.value,
            connection_name=adapter.connection_name,
        )
        if existing_state:
            cursor = existing_state.cursor

    try:
        observations, next_cursor, parse_errors = adapter.collect(
            workspace_id=args.workspace,
            project_id=args.project,
            cursor=cursor,
            limit=args.limit,
        )
    except SourceFetchError as exc:
        store.upsert_connection_state(
            SourceConnectionState(
                workspace_id=args.workspace,
                project_id=args.project,
                source_type=SourceType.STACK_EXCHANGE,
                connection_name=adapter.connection_name,
                enabled=True,
                permission_status=adapter.permission_status,
                cursor=cursor,
                last_status=exc.connection_status,
                last_error=str(exc),
            )
        )
        print(json.dumps({"error": str(exc), "status": exc.connection_status.value}, indent=2))
        return 1

    report = store.ingest_observations(
        observations,
        source_type=SourceType.STACK_EXCHANGE.value,
        connection_name=adapter.connection_name,
        next_cursor=next_cursor,
        initial_errors=parse_errors,
    )
    store.upsert_connection_state(
        SourceConnectionState(
            workspace_id=args.workspace,
            project_id=args.project,
            source_type=SourceType.STACK_EXCHANGE,
            connection_name=adapter.connection_name,
            enabled=True,
            permission_status=adapter.permission_status,
            cursor=next_cursor,
            last_successful_run_at=utc_now(),
            last_status=ConnectionStatus.OK,
        )
    )
    print(json.dumps(report.model_dump(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
