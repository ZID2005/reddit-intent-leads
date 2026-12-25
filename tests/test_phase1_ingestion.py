"""Offline unit tests for SignalRadar 2.0 Phase 1 ingestion & retryable states."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from backend.import_fixture import main as import_fixture_main, run_import
from backend.sources.base import PolicyBlockedError, SourceAdapter
from backend.sources.fixture_adapter import FixtureAdapter
from backend.sources.observation_store import (
    InMemoryObservationStore,
    SupabaseObservationStore,
)
from backend.sources.schema import (
    CanonicalObservation,
    ClassificationStatus,
    ConnectionStatus,
    InvalidStatusTransitionError,
    PermissionStatus,
    SourceConnectionState,
    SourceType,
    compute_content_fingerprint,
    compute_retry_backoff_seconds,
)

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "backend" / "fixtures"


class _DisabledSocialAdapter(SourceAdapter):
    source_type = SourceType.REDDIT
    connection_name = "reddit_unconfirmed"
    enabled = False
    permission_status = PermissionStatus.UNCONFIRMED

    def fetch(self, cursor=None, limit=None):
        raise AssertionError("fetch() must never run when policy blocks the adapter")

    def normalize(self, raw_record, *, workspace_id="default", project_id="default"):
        raise AssertionError("normalize() must never run when policy blocks the adapter")


class TestPhase1Ingestion(unittest.TestCase):
    def test_synthetic_json_import_is_idempotent_and_flags_copies(self):
        store = InMemoryObservationStore()
        json_path = FIXTURES_DIR / "synthetic_observations.json"

        report1 = run_import(json_path, store=store, workspace_id="ws-1", project_id="proj-1")
        # 11 records: 1 exact duplicate (syn-001), 1 near-duplicate copy (syn-005), 9 unique
        self.assertEqual(report1.fetched, 11)
        self.assertEqual(report1.inserted, 10)
        self.assertEqual(report1.exact_duplicates, 1)
        self.assertEqual(report1.fingerprint_matches, 1)
        self.assertEqual(report1.rejected, 0)
        self.assertEqual(report1.queued, 10)
        self.assertEqual(report1.next_cursor, "11")

        # Replaying the exact same file inserts zero new rows
        report2 = run_import(json_path, store=store, workspace_id="ws-1", project_id="proj-1")
        self.assertEqual(report2.inserted, 0)
        self.assertEqual(report2.exact_duplicates, 11)
        self.assertEqual(report2.fingerprint_matches, 0)
        self.assertEqual(report2.queued, 0)

        # Verify near-duplicate links back to the original unique observation
        claimable = store.list_claimable_for_classification(workspace_id="ws-1", limit=50)
        orig = next(o for o in claimable if o.external_id == "syn-001")
        copy = next(o for o in claimable if o.external_id == "syn-005")
        self.assertFalse(orig.is_duplicate_content)
        self.assertIsNone(orig.duplicate_of_id)
        self.assertTrue(copy.is_duplicate_content)
        self.assertEqual(copy.duplicate_of_id, orig.id)

        # Verify connection checkpoint was recorded
        state = store.get_connection_state(
            workspace_id="ws-1",
            project_id="proj-1",
            source_type="synthetic",
            connection_name="fixture:synthetic_observations.json",
        )
        self.assertIsNotNone(state)
        self.assertEqual(state.cursor, "11")
        self.assertEqual(state.last_status, ConnectionStatus.OK)
        self.assertIsNotNone(state.last_successful_run_at)

    def test_csv_fixture_import_and_fingerprint_normalization(self):
        store = InMemoryObservationStore()
        csv_path = FIXTURES_DIR / "synthetic_observations.csv"

        report = run_import(
            csv_path,
            store=store,
            source_type=SourceType.CSV_IMPORT,
            permission_status=PermissionStatus.CONSENTED,
        )
        self.assertEqual(report.fetched, 3)
        self.assertEqual(report.inserted, 3)
        self.assertEqual(report.exact_duplicates, 0)
        self.assertEqual(report.fingerprint_matches, 1)

        items = store.list_claimable_for_classification(limit=10)
        by_ext = {o.external_id: o for o in items}
        self.assertEqual(by_ext["csv-003"].duplicate_of_id, by_ext["csv-001"].id)
        self.assertEqual(by_ext["csv-001"].raw_metadata["tags"], ["pain_point", "time_lost"])

    def test_bad_row_is_rejected_without_aborting_valid_rows(self):
        adapter = FixtureAdapter(FIXTURES_DIR / "synthetic_observations.csv")
        obs, next_cursor, errors = adapter.collect(limit=1)
        self.assertEqual(len(obs), 1)
        self.assertEqual(next_cursor, "1")
        self.assertEqual(errors, [])

        # Confirm missing body/invalid source_type fails row normalization cleanly
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump(
                [
                    {"external_id": "ok-1", "body": "Valid observation text."},
                    {"external_id": "bad-empty-body", "body": ""},
                    {"external_id": "bad-source", "source_type": "unknown_site", "body": "Hello"},
                ],
                tmp,
            )
            tmp_path = Path(tmp.name)

        try:
            store = InMemoryObservationStore()
            report = run_import(tmp_path, store=store)
            self.assertEqual(report.fetched, 3)
            self.assertEqual(report.inserted, 1)
            self.assertEqual(report.rejected, 2)
            self.assertEqual(len(report.errors), 2)
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_retryable_failure_backoff_and_terminal_escalation(self):
        store = InMemoryObservationStore()
        obs = CanonicalObservation(
            source_type=SourceType.SYNTHETIC,
            external_id="retry-1",
            title="Timeout test",
            body="We need a faster way to approve design drafts.",
        )
        store.ingest_observations([obs])

        t0 = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)

        # Attempt 1: queued -> processing -> failed_retryable (30s backoff)
        s1 = store.transition_status(obs.id, ClassificationStatus.PROCESSING, now=t0)
        self.assertEqual(s1.attempt_count, 1)
        f1 = store.transition_status(
            obs.id,
            ClassificationStatus.FAILED_RETRYABLE,
            error_message="groq_timeout\nraw_secret_removed",
            max_attempts=3,
            base_backoff_seconds=30,
            now=t0,
        )
        self.assertEqual(f1.classification_status, ClassificationStatus.FAILED_RETRYABLE)
        self.assertEqual(f1.next_retry_at, t0 + timedelta(seconds=30))
        self.assertNotIn("\n", f1.last_error or "")

        # Before backoff window expires, it must NOT be claimable
        self.assertEqual(
            store.list_claimable_for_classification(now=t0 + timedelta(seconds=10)),
            [],
        )
        # Once backoff expires, it IS claimable again
        due = store.list_claimable_for_classification(now=t0 + timedelta(seconds=30))
        self.assertEqual([o.id for o in due], [obs.id])

        # Attempt 2: backoff doubles to 60s
        store.transition_status(obs.id, ClassificationStatus.PROCESSING, now=t0 + timedelta(seconds=31))
        f2 = store.transition_status(
            obs.id,
            ClassificationStatus.FAILED_RETRYABLE,
            error_message="json_parse_error",
            max_attempts=3,
            base_backoff_seconds=30,
            now=t0 + timedelta(seconds=31),
        )
        self.assertEqual(f2.classification_status, ClassificationStatus.FAILED_RETRYABLE)
        self.assertEqual(f2.attempt_count, 2)
        self.assertEqual(f2.next_retry_at, t0 + timedelta(seconds=91))

        # Attempt 3: escalates automatically to failed_terminal
        store.transition_status(obs.id, ClassificationStatus.PROCESSING, now=t0 + timedelta(seconds=100))
        f3 = store.transition_status(
            obs.id,
            ClassificationStatus.FAILED_RETRYABLE,
            error_message="json_parse_error",
            max_attempts=3,
            base_backoff_seconds=30,
            now=t0 + timedelta(seconds=100),
        )
        self.assertEqual(f3.classification_status, ClassificationStatus.FAILED_TERMINAL)
        self.assertIsNone(f3.next_retry_at)
        self.assertEqual(
            store.list_claimable_for_classification(now=t0 + timedelta(days=1)),
            [],
        )

        # Manual replay resets attempts and re-queues cleanly
        replayed = store.transition_status(obs.id, ClassificationStatus.QUEUED, now=t0 + timedelta(days=2))
        self.assertEqual(replayed.classification_status, ClassificationStatus.QUEUED)
        self.assertEqual(replayed.attempt_count, 0)
        self.assertIsNone(replayed.last_error)

    def test_invalid_status_transition_is_rejected(self):
        store = InMemoryObservationStore()
        obs = CanonicalObservation(
            source_type=SourceType.SYNTHETIC,
            external_id="state-1",
            body="Need better stakeholder sign-off workflows.",
        )
        store.ingest_observations([obs])

        with self.assertRaises(InvalidStatusTransitionError):
            store.transition_status(obs.id, ClassificationStatus.SCORED)

    def test_backoff_is_capped(self):
        self.assertEqual(compute_retry_backoff_seconds(1, base_seconds=30, cap_seconds=3600), 30)
        self.assertEqual(compute_retry_backoff_seconds(2, base_seconds=30, cap_seconds=3600), 60)
        self.assertEqual(compute_retry_backoff_seconds(20, base_seconds=30, cap_seconds=3600), 3600)

    def test_policy_blocks_disabled_or_unconfirmed_adapter(self):
        adapter = _DisabledSocialAdapter()
        with self.assertRaises(PolicyBlockedError):
            adapter.collect()

        blocked_fixture = FixtureAdapter(
            FIXTURES_DIR / "synthetic_observations.csv",
            permission_status=PermissionStatus.UNCONFIRMED,
        )
        with self.assertRaises(PolicyBlockedError):
            blocked_fixture.collect()

    def test_delete_expired_observations(self):
        store = InMemoryObservationStore()
        now = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
        expired = CanonicalObservation(
            source_type=SourceType.INTERVIEW,
            external_id="exp-1",
            body="Temporary interview note.",
            expires_at=now - timedelta(minutes=5),
        )
        active = CanonicalObservation(
            source_type=SourceType.INTERVIEW,
            external_id="act-1",
            body="Fresh interview note.",
            expires_at=now + timedelta(days=30),
        )
        store.ingest_observations([expired, active])
        deleted = store.delete_expired(now=now)
        self.assertEqual(deleted, 1)
        self.assertIsNone(store.get_by_id(expired.id))
        self.assertIsNotNone(store.get_by_id(active.id))

    def test_fingerprint_ignores_case_and_punctuation(self):
        fp1 = compute_content_fingerprint("Hello, World!", "We lose 4-5 hours every week.")
        fp2 = compute_content_fingerprint("hello world", "we lose 4 5 hours every week!!")
        self.assertEqual(fp1, fp2)

    def test_supabase_store_handles_23505_duplicate_gracefully(self):
        mock_client = MagicMock()
        # _canonical_exists -> False, _find_first_by_fingerprint -> None
        select_chain = mock_client.table.return_value.select.return_value
        select_chain.eq.return_value = select_chain
        select_chain.order.return_value = select_chain
        select_chain.limit.return_value.execute.return_value = MagicMock(data=[])
        # Concurrent insert triggers Postgres unique violation
        mock_client.table.return_value.insert.return_value.execute.side_effect = Exception(
            "23505: duplicate key value violates unique constraint"
        )

        store = SupabaseObservationStore(client=mock_client)
        obs = CanonicalObservation(
            source_type=SourceType.SYNTHETIC,
            external_id="race-1",
            body="Concurrent import test.",
        )
        report = store.ingest_observations([obs])
        self.assertEqual(report.inserted, 0)
        self.assertEqual(report.exact_duplicates, 1)
        self.assertEqual(report.rejected, 0)

    def test_import_fixture_cli_memory_mode(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = import_fixture_main(
                [str(FIXTURES_DIR / "synthetic_observations.json"), "--store", "memory"]
            )
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["inserted"], 10)
        self.assertEqual(payload["exact_duplicates"], 1)
        self.assertEqual(payload["fingerprint_matches"], 1)


if __name__ == "__main__":
    unittest.main()
