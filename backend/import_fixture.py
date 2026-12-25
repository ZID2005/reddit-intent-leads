"""Replayable CLI entry point for importing CSV/JSON observation fixtures.

Usage:
    python -m backend.import_fixture backend/fixtures/synthetic_observations.json
    python -m backend.import_fixture backend/fixtures/synthetic_observations.csv --store memory
    python -m backend.import_fixture path/to/notes.csv --store supabase --source-type interview --permission consented
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from backend.sources.fixture_adapter import FixtureAdapter
from backend.sources.observation_store import (
    InMemoryObservationStore,
    ObservationStore,
    SupabaseObservationStore,
)
from backend.sources.schema import (
    AccessScope,
    ConnectionStatus,
    IngestionReport,
    PermissionStatus,
    SourceConnectionState,
    SourceType,
    utc_now,
)


def run_import(
    file_path: str | Path,
    *,
    store: ObservationStore,
    workspace_id: str = "default",
    project_id: str = "default",
    source_type: SourceType = SourceType.SYNTHETIC,
    permission_status: PermissionStatus = PermissionStatus.SYNTHETIC,
    access_scope: AccessScope = AccessScope.PRIVATE_IMPORT,
    cursor: str | None = None,
    limit: int | None = None,
) -> IngestionReport:
    """Import one CSV/JSON fixture file into *store* and persist checkpoint state."""
    adapter = FixtureAdapter(
        file_path,
        default_source_type=source_type,
        default_access_scope=access_scope,
        permission_status=permission_status,
        enabled=True,
    )
    observations, next_cursor, parse_errors = adapter.collect(
        workspace_id=workspace_id,
        project_id=project_id,
        cursor=cursor,
        limit=limit,
    )
    report = store.ingest_observations(
        observations,
        source_type=adapter.source_type.value,
        connection_name=adapter.connection_name,
        next_cursor=next_cursor,
        initial_errors=parse_errors,
    )
    store.upsert_connection_state(
        SourceConnectionState(
            workspace_id=workspace_id,
            project_id=project_id,
            source_type=adapter.source_type,
            connection_name=adapter.connection_name,
            enabled=True,
            permission_status=permission_status,
            cursor=next_cursor,
            last_successful_run_at=utc_now(),
            last_status=ConnectionStatus.OK,
        )
    )
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import permitted CSV/JSON observations into SignalRadar 2.0.",
    )
    parser.add_argument("file", help="Path to a .json or .csv observation file.")
    parser.add_argument(
        "--store",
        choices=("memory", "supabase"),
        default="memory",
        help="Target store ('memory' for safe offline dry runs, 'supabase' for live DB).",
    )
    parser.add_argument("--workspace", default="default", help="Workspace ID (default: default).")
    parser.add_argument("--project", default="default", help="Project ID (default: default).")
    parser.add_argument(
        "--source-type",
        choices=[st.value for st in SourceType],
        default=SourceType.SYNTHETIC.value,
        help="Default source_type when rows do not specify one.",
    )
    parser.add_argument(
        "--permission",
        choices=[ps.value for ps in PermissionStatus],
        default=PermissionStatus.SYNTHETIC.value,
        help="Permission status for this import batch.",
    )
    parser.add_argument("--cursor", default=None, help="Optional starting row offset.")
    parser.add_argument("--limit", type=int, default=None, help="Optional max rows to read.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    store: ObservationStore = (
        SupabaseObservationStore() if args.store == "supabase" else InMemoryObservationStore()
    )
    report = run_import(
        args.file,
        store=store,
        workspace_id=args.workspace,
        project_id=args.project,
        source_type=SourceType(args.source_type),
        permission_status=PermissionStatus(args.permission),
        cursor=args.cursor,
        limit=args.limit,
    )
    print(json.dumps(report.model_dump(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
