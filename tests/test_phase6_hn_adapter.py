"""Offline unit tests for Phase 6 zero-cost Hacker News Algolia adapter."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

import requests

from backend.sources.base import PolicyBlockedError
from backend.sources.hn_adapter import HackerNewsAdapter, SourceFetchError
from backend.sources.observation_store import InMemoryObservationStore
from backend.sources.schema import ConnectionStatus, SourceType


def _mock_hn_response(status_code: int, hits: list[dict] | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = {"hits": hits or []}
    return resp


class TestPhase6HackerNewsAdapter(unittest.TestCase):
    def test_fetch_normalizes_html_omits_author_and_advances_cursor(self):
        captured = {}

        def _fake_get(url, params=None, headers=None, timeout=None):
            captured["url"] = url
            captured["params"] = params
            return _mock_hn_response(
                200,
                [
                    {
                        "objectID": "42001",
                        "title": "Ask HN: Client approval workflow tools?",
                        "story_text": "<p>We waste hours in email threads &amp; outdated PDFs.</p>",
                        "author": "should_not_be_stored",
                        "created_at": "2026-12-20T12:00:00Z",
                        "created_at_i": 1797768000,
                    },
                    {
                        "objectID": "42002",
                        "story_title": "Project tools for studios",
                        "comment_text": "Tried Asana &amp; Trello; clients hate creating accounts.",
                        "author": "also_omitted",
                        "created_at": "2026-12-21T09:00:00Z",
                        "created_at_i": 1797843600,
                    },
                ],
            )

        adapter = HackerNewsAdapter(
            "client approval",
            topic="client_approvals",
            segment_hint="small_design_team",
            get_fn=_fake_get,
        )
        obs, next_cursor, errors = adapter.collect(
            workspace_id="ws-hn",
            project_id="proj-hn",
            cursor="1797700000",
            limit=5,
        )
        self.assertEqual(errors, [])
        self.assertEqual(len(obs), 2)
        self.assertEqual(next_cursor, "1797843600")
        self.assertEqual(captured["params"]["numericFilters"], "created_at_i>1797700000")

        # HTML stripped + entities unescaped + no author username persisted
        self.assertEqual(obs[0].source_type, SourceType.HACKER_NEWS)
        self.assertEqual(obs[0].source_url_or_ref, "https://news.ycombinator.com/item?id=42001")
        self.assertIn("email threads & outdated PDFs.", obs[0].body)
        self.assertNotIn("<p>", obs[0].body)
        self.assertNotIn("should_not_be_stored", str(obs[0].raw_metadata))
        self.assertEqual(obs[0].raw_metadata["topic"], "client_approvals")

        # Idempotent ingest into store
        store = InMemoryObservationStore()
        r1 = store.ingest_observations(obs, source_type="hacker_news", connection_name=adapter.connection_name)
        r2 = store.ingest_observations(obs, source_type="hacker_news", connection_name=adapter.connection_name)
        self.assertEqual(r1.inserted, 2)
        self.assertEqual(r2.inserted, 0)
        self.assertEqual(r2.exact_duplicates, 2)

    def test_disabled_adapter_blocked_by_policy(self):
        adapter = HackerNewsAdapter("client approval", enabled=False)
        with self.assertRaises(PolicyBlockedError):
            adapter.collect()

    def test_rate_limit_and_timeout_raise_typed_status(self):
        a_429 = HackerNewsAdapter("q", get_fn=lambda *a, **kw: _mock_hn_response(429))
        with self.assertRaises(SourceFetchError) as ctx1:
            a_429.fetch()
        self.assertEqual(ctx1.exception.connection_status, ConnectionStatus.RATE_LIMITED)

        def _timeout(*a, **kw):
            raise requests.exceptions.Timeout("slow")

        a_to = HackerNewsAdapter("q", get_fn=_timeout)
        with self.assertRaises(SourceFetchError) as ctx2:
            a_to.fetch()
        self.assertEqual(ctx2.exception.connection_status, ConnectionStatus.TIMEOUT)


if __name__ == "__main__":
    unittest.main()
