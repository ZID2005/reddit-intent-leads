"""Offline unit tests for Phase 7 (HN tuning, Stack Exchange adapter, workspaces & health)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.auth_deps as auth_deps
import backend.intelligence_router as intel_router
from backend.sources.hn_adapter import HackerNewsAdapter
from backend.sources.schema import ConnectionStatus, SourceType
from backend.sources.stackexchange_adapter import StackExchangeAdapter
from backend.sources.hn_adapter import SourceFetchError


def _mock_resp(status: int, payload: dict):
    r = MagicMock(status_code=status)
    r.json.return_value = payload
    return r


class TestPhase7SourcesAndHealth(unittest.TestCase):
    def test_hn_exact_phrase_title_only_and_min_length(self):
        captured = {}

        def _fake_get(url, params=None, headers=None, timeout=None):
            captured["params"] = params
            return _mock_resp(
                200,
                {
                    "hits": [
                        {"objectID": "1", "title": "Short", "story_text": "Too short", "created_at_i": 100},
                        {
                            "objectID": "2",
                            "title": "Client approval workflow pain",
                            "story_text": "<p>We spend four hours every week chasing client sign-off across email threads.</p>",
                            "created_at_i": 200,
                        },
                    ]
                },
            )

        adapter = HackerNewsAdapter(
            "client approval",
            exact_phrase=True,
            restrict_title=True,
            min_body_chars=30,
            get_fn=_fake_get,
        )
        obs, cursor, errors = adapter.collect(limit=5)
        self.assertEqual(captured["params"]["query"], '"client approval"')
        self.assertEqual(captured["params"]["restrictSearchableAttributes"], "title")
        self.assertEqual(len(obs), 1)
        self.assertEqual(len(errors), 1)
        self.assertEqual(obs[0].external_id, "2")
        self.assertEqual(cursor, "200")

    def test_stackexchange_adapter_normalizes_omits_owner_and_advances_fromdate(self):
        captured = {}

        def _fake_get(url, params=None, headers=None, timeout=None):
            captured["params"] = params
            return _mock_resp(
                200,
                {
                    "items": [
                        {
                            "question_id": 9001,
                            "title": "Handling client sign-off &amp; approval cycles?",
                            "body": "<p>Our team wastes time on outdated PDF approvals.</p>",
                            "link": "https://pm.stackexchange.com/questions/9001",
                            "creation_date": 1798000000,
                            "tags": ["client-management", "workflow"],
                            "owner": {"display_name": "secret_person", "user_id": 42},
                        }
                    ]
                },
            )

        adapter = StackExchangeAdapter(
            "client approval",
            site="pm",
            topic="client_approvals",
            get_fn=_fake_get,
        )
        obs, cursor, errors = adapter.collect(cursor="1797999900", limit=5)
        self.assertEqual(errors, [])
        self.assertEqual(captured["params"]["fromdate"], 1797999901)
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0].source_type, SourceType.STACK_EXCHANGE)
        self.assertEqual(obs[0].external_id, "pm:9001")
        self.assertEqual(obs[0].title, "Handling client sign-off & approval cycles?")
        self.assertNotIn("secret_person", str(obs[0].raw_metadata))
        self.assertEqual(cursor, "1798000000")

    def test_stackexchange_rate_limit_and_api_error(self):
        a_429 = StackExchangeAdapter("q", get_fn=lambda *a, **kw: _mock_resp(429, {}))
        with self.assertRaises(SourceFetchError) as c1:
            a_429.fetch()
        self.assertEqual(c1.exception.connection_status, ConnectionStatus.RATE_LIMITED)

        a_err = StackExchangeAdapter("q", get_fn=lambda *a, **kw: _mock_resp(200, {"error_id": 502, "error_name": "throttle_violation"}))
        with self.assertRaises(SourceFetchError) as c2:
            a_err.fetch()
        self.assertEqual(c2.exception.connection_status, ConnectionStatus.RATE_LIMITED)

        def _timeout(*a, **kw):
            raise requests.exceptions.Timeout("timeout")

        a_to = StackExchangeAdapter("q", get_fn=_timeout)
        with self.assertRaises(SourceFetchError) as c3:
            a_to.fetch()
        self.assertEqual(c3.exception.connection_status, ConnectionStatus.TIMEOUT)

    def test_workspaces_health_and_purge_endpoints(self):
        app = FastAPI()
        app.include_router(intel_router.router)

        orig_ver = auth_deps._token_verifier_override
        orig_mem = auth_deps._membership_checker_override
        orig_ws = intel_router._workspace_store_override
        orig_hp = intel_router._health_loader_override
        orig_pg = intel_router._purge_fn_override

        ws_list = [{"id": "ws-a", "name": "Workspace A", "role": "owner"}]

        def _ws_store(op, uid, data):
            if op == "list":
                return ws_list
            row = {"id": data["id"], "name": data["name"], "owner_user_id": uid, "role": "owner"}
            ws_list.append(row)
            return row

        auth_deps._token_verifier_override = lambda tok: "alice" if tok == "tok-a" else None
        auth_deps._membership_checker_override = lambda uid, ws: uid == "alice" and ws == "ws-a"
        intel_router._workspace_store_override = _ws_store
        intel_router._health_loader_override = lambda ws: {"workspace_id": ws, "observations_total": 4}
        intel_router._purge_fn_override = lambda ws: 2
        try:
            c = TestClient(app)
            self.assertEqual(c.get("/api/intelligence/workspaces").status_code, 401)
            self.assertEqual(c.get("/api/intelligence/health?workspace_id=ws-a").status_code, 401)

            hdr = {"Authorization": "Bearer tok-a"}
            self.assertEqual(c.get("/api/intelligence/workspaces", headers=hdr).json()["count"], 1)
            created = c.post("/api/intelligence/workspaces", json={"id": "ws-new", "name": "New WS"}, headers=hdr)
            self.assertEqual(created.status_code, 200)
            self.assertEqual(created.json()["role"], "owner")

            # Cross-workspace health & purge blocked
            self.assertEqual(c.get("/api/intelligence/health?workspace_id=ws-bob", headers=hdr).status_code, 403)
            self.assertEqual(c.post("/api/intelligence/retention/purge?workspace_id=ws-bob", headers=hdr).status_code, 403)

            # Own workspace allowed
            self.assertEqual(c.get("/api/intelligence/health?workspace_id=ws-a", headers=hdr).json()["observations_total"], 4)
            self.assertEqual(c.post("/api/intelligence/retention/purge?workspace_id=ws-a", headers=hdr).json()["deleted_expired"], 2)
        finally:
            auth_deps._token_verifier_override = orig_ver
            auth_deps._membership_checker_override = orig_mem
            intel_router._workspace_store_override = orig_ws
            intel_router._health_loader_override = orig_hp
            intel_router._purge_fn_override = orig_pg


if __name__ == "__main__":
    unittest.main()
