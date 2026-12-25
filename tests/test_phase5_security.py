"""Offline security & authorization tests for SignalRadar 2.0 Phase 5."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import backend.auth_deps as auth_deps
import backend.subscription_service as sub_service
from backend.app_entry import app


class TestPhase5Security(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self._orig_ver = auth_deps._token_verifier_override
        self._orig_mem = auth_deps._membership_checker_override
        auth_deps._token_verifier_override = lambda tok: {
            "tok-alice": "alice",
            "tok-bob": "bob",
        }.get(tok)
        auth_deps._membership_checker_override = lambda uid, ws: (uid, ws) in {
            ("alice", "ws-alice"),
            ("bob", "ws-bob"),
        }

    def tearDown(self):
        auth_deps._token_verifier_override = self._orig_ver
        auth_deps._membership_checker_override = self._orig_mem

    def test_unauthenticated_and_forged_x_user_id_rejected_with_401(self):
        forged = {"X-User-Id": "alice"}
        self.assertEqual(self.client.get("/api/subscription/status", headers=forged).status_code, 401)
        self.assertEqual(self.client.get("/api/payments/status", headers=forged).status_code, 401)
        self.assertEqual(
            self.client.post("/api/scheduler/run", headers=forged).status_code, 401
        )
        self.assertEqual(
            self.client.post("/api/scheduler/config", json={"interval_hours": 6}, headers=forged).status_code, 401
        )
        self.assertEqual(
            self.client.post("/api/auth/email/test", json={"email": "test@example.com"}, headers=forged).status_code, 401
        )
        self.assertEqual(
            self.client.post(
                "/api/outreach/generate",
                json={
                    "post_id": "1",
                    "channel": "reddit",
                    "title": "t",
                    "subreddit": "SaaS",
                    "category": "pain_point",
                    "intent_score": 80,
                    "lead_summary": "s",
                },
                headers=forged,
            ).status_code,
            401,
        )
        self.assertEqual(self.client.get("/api/intelligence/opportunities", headers=forged).status_code, 401)
        self.assertEqual(self.client.get("/api/validation/tests", headers=forged).status_code, 401)
        self.assertEqual(
            self.client.get("/api/notifications/preferences?user_id=alice", headers=forged).status_code, 401
        )

    def test_invalid_bearer_token_rejected_with_401(self):
        bad = {"Authorization": "Bearer expired-or-fake"}
        self.assertEqual(self.client.get("/api/subscription/status", headers=bad).status_code, 401)
        self.assertEqual(self.client.get("/api/intelligence/signals", headers=bad).status_code, 401)

    def test_self_upgrade_to_pro_blocked_with_403(self):
        resp = self.client.post(
            "/api/subscription/upgrade",
            json={"plan": "pro"},
            headers={"Authorization": "Bearer tok-alice"},
        )
        self.assertEqual(resp.status_code, 403)
        self.assertIn("verified payment", resp.json()["detail"])

    def test_cross_user_and_cross_workspace_isolation_returns_403(self):
        alice_hdr = {"Authorization": "Bearer tok-alice"}
        self.assertEqual(
            self.client.get("/api/intelligence/opportunities?workspace_id=ws-bob&project_id=p1", headers=alice_hdr).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/validation/tests?workspace_id=ws-bob&project_id=p1", headers=alice_hdr).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/notifications/preferences?user_id=bob", headers=alice_hdr).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/notifications/outbox?user_id=bob", headers=alice_hdr).status_code,
            403,
        )

    @patch.dict("os.environ", {"TELEGRAM_WEBHOOK_SECRET": "super-secret-hook"})
    def test_telegram_webhook_secret_enforced(self):
        payload = {"chat_id": "123", "command_or_data": "/stop"}
        r_bad = self.client.post(
            "/api/notifications/telegram/webhook",
            json=payload,
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        self.assertEqual(r_bad.status_code, 403)

    @patch.dict("os.environ", {"SCHEDULER_ADMIN_KEY": "adm-secret-123"})
    def test_admin_key_grants_config_access_wrong_key_401(self):
        r_bad = self.client.post(
            "/api/scheduler/config",
            json={"interval_hours": 6},
            headers={"X-Admin-Key": "wrong"},
        )
        self.assertEqual(r_bad.status_code, 401)

    @patch("backend.subscription_service.get_supabase_client")
    @patch("backend.subscription_service.get_user_plan", return_value="free")
    def test_usage_limit_checks_fail_closed_on_db_outage(self, _mock_plan, mock_get_client):
        mock_db = MagicMock()
        mock_db.table.side_effect = RuntimeError("connection reset by peer")
        mock_get_client.return_value = mock_db
        self.assertFalse(sub_service.can_generate_outreach("alice"))
        self.assertFalse(sub_service.can_export_csv("alice"))


if __name__ == "__main__":
    unittest.main()
