"""Offline unit tests for Phase 4 (Validation Workspace & Opt-in Telegram Alerts)."""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.validation_router as vr
from backend.notifications.telegram_service import (
    InMemoryNotificationStore,
    NotificationOutboxItem,
    NotificationPreferences,
    OutboxStatus,
    TelegramDeliveryClient,
    dispatch_pending_outbox,
    generate_link_code,
    handle_telegram_callback,
    hash_link_code,
    is_in_quiet_hours,
    matches_preferences,
)
from backend.validation.models import (
    BuyerCommitment,
    DecisionState,
    TestConfidence,
    ValidationTestRecord,
)
from backend.validation.store import InMemoryValidationStore


class TestPhase4ValidationAndTelegram(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
        self.vstore = InMemoryValidationStore()
        self.nstore = InMemoryNotificationStore()

    def test_validation_test_requires_consent_and_tracks_decision_history(self):
        with self.assertRaises(ValueError):
            self.vstore.create_test(
                ValidationTestRecord(
                    hypothesis="Unconsented test",
                    consent_confirmed=False,
                )
            )

        rec = self.vstore.create_test(
            ValidationTestRecord(
                workspace_id="ws-4",
                project_id="proj-4",
                hypothesis="Design teams will pay $39/mo for zero-login client approvals.",
                interview_notes="Spoke with 2 studio founders (consented).",
                buyer_commitment=BuyerCommitment.MEETING_BOOKED,
            )
        )
        self.assertEqual(len(rec.decision_history), 1)
        self.assertEqual(rec.decision, DecisionState.EXPLORING)

        updated = self.vstore.record_decision(
            rec.id,
            decision=DecisionState.GO,
            confidence=TestConfidence.HIGH,
            buyer_commitment=BuyerCommitment.PAID_PILOT,
            rationale="First studio agreed to paid 30-day pilot.",
            now=self.now,
        )
        self.assertEqual(updated.decision, DecisionState.GO)
        self.assertEqual(updated.buyer_commitment, BuyerCommitment.PAID_PILOT)
        self.assertEqual(len(updated.decision_history), 2)
        self.assertEqual(updated.decision_history[-1]["decision"], "go")

    def test_telegram_link_code_expiry_and_stop(self):
        code = generate_link_code()
        prefs = NotificationPreferences(
            user_id="u-1",
            workspace_id="ws-4",
            link_code_hash=hash_link_code(code),
            link_code_expires_at=self.now + timedelta(minutes=10),
        )
        self.nstore.upsert_preferences(prefs)

        # Wrong code rejected
        bad = handle_telegram_callback(
            self.nstore, self.vstore, chat_id="999", user_id="u-1",
            command_or_data="/start WRONG123", now=self.now,
        )
        self.assertFalse(bad["ok"])

        # Expired code rejected
        expired = handle_telegram_callback(
            self.nstore, self.vstore, chat_id="999", user_id="u-1",
            command_or_data=f"/start {code}", now=self.now + timedelta(minutes=15),
        )
        self.assertFalse(expired["ok"])

        # Valid code links once and clears hash
        linked = handle_telegram_callback(
            self.nstore, self.vstore, chat_id="999", user_id="u-1",
            command_or_data=f"/start {code}", now=self.now + timedelta(minutes=2),
        )
        self.assertTrue(linked["ok"])
        after = self.nstore.get_preferences("u-1")
        self.assertEqual(after.telegram_chat_id, "999")
        self.assertIsNone(after.link_code_hash)
        self.assertTrue(after.enabled)

        # /stop unlinks cleanly
        stopped = handle_telegram_callback(
            self.nstore, self.vstore, chat_id="999", command_or_data="/stop", now=self.now
        )
        self.assertEqual(stopped["action"], "unlinked")
        self.assertIsNone(self.nstore.get_preferences("u-1").telegram_chat_id)

    def test_quiet_hours_and_preference_matching(self):
        prefs = NotificationPreferences(
            user_id="u-2",
            enabled=True,
            paused=False,
            telegram_chat_id="12345",
            opt_in_categories=["buying_intent"],
            min_relevance=70,
            min_purchase_intent=60,
            timezone="UTC",
            quiet_hours_start=22,
            quiet_hours_end=7,
        )
        self.assertTrue(is_in_quiet_hours(prefs, datetime(2026, 12, 25, 23, 0, tzinfo=timezone.utc)))
        self.assertTrue(is_in_quiet_hours(prefs, datetime(2026, 12, 25, 3, 0, tzinfo=timezone.utc)))
        self.assertFalse(is_in_quiet_hours(prefs, datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)))

        self.assertTrue(matches_preferences(prefs, category="buying_intent", relevance=90, purchase_intent=80))
        self.assertFalse(matches_preferences(prefs, category="discussion", relevance=90, purchase_intent=80))
        self.assertFalse(matches_preferences(prefs, category="buying_intent", relevance=50, purchase_intent=80))

    def test_outbox_dedupe_sends_exact_one_alert_and_handles_429(self):
        prefs = NotificationPreferences(
            user_id="u-3",
            enabled=True,
            paused=False,
            telegram_chat_id="555",
            quiet_hours_start=None,
            quiet_hours_end=None,
        )
        self.nstore.upsert_preferences(prefs)

        item1 = NotificationOutboxItem(
            user_id="u-3",
            signal_key="cluster:client_approvals:v1",
            target_id="c-1",
            summary_text="Strong client approval opportunity (4 independent observations).",
        )
        item_dup = item1.model_copy(update={"id": "dup-id"})
        _, c1 = self.nstore.enqueue_outbox(item1)
        _, c2 = self.nstore.enqueue_outbox(item_dup)
        self.assertTrue(c1)
        self.assertFalse(c2)

        # First attempt returns Telegram 429 retry_after=15
        r429 = MagicMock(status_code=429)
        r429.json.return_value = {"parameters": {"retry_after": 15}}
        client_429 = TelegramDeliveryClient(bot_token="fake-token", post_fn=lambda *a, **kw: r429)
        s1 = dispatch_pending_outbox(self.nstore, client_429, now=self.now)
        self.assertEqual(s1["retryable"], 1)
        self.assertEqual(s1["sent"], 0)

        # Second attempt succeeds after backoff (mock mode -> zero external calls)
        client_mock = TelegramDeliveryClient(bot_token="")
        s2 = dispatch_pending_outbox(self.nstore, client_mock, now=self.now + timedelta(seconds=20))
        self.assertEqual(s2["sent"], 1)
        self.assertEqual(self.nstore.list_outbox(user_id="u-3")[0].status, OutboxStatus.SENT)

    def test_callback_idempotency_and_pause(self):
        self.nstore.upsert_preferences(
            NotificationPreferences(user_id="u-4", workspace_id="ws-4", enabled=True, telegram_chat_id="777")
        )
        # Unauthorized chat rejected
        unauth = handle_telegram_callback(
            self.nstore, self.vstore, chat_id="unknown", command_or_data="save:cluster:c-1", update_id="1"
        )
        self.assertFalse(unauth["ok"])

        # Same update_id twice records feedback once
        r1 = handle_telegram_callback(
            self.nstore, self.vstore, chat_id="777", command_or_data="save:cluster:c-1", update_id="upd-1"
        )
        r2 = handle_telegram_callback(
            self.nstore, self.vstore, chat_id="777", command_or_data="save:cluster:c-1", update_id="upd-1"
        )
        self.assertFalse(r1["duplicate_callback"])
        self.assertTrue(r2["duplicate_callback"])
        self.assertEqual(len(self.vstore.list_feedback(workspace_id="ws-4")), 1)

        # Pause callback pauses alerts
        handle_telegram_callback(self.nstore, self.vstore, chat_id="777", command_or_data="pause:alerts:all")
        self.assertTrue(self.nstore.get_preferences("u-4").paused)

    def test_phase4_routers_end_to_end(self):
        import backend.auth_deps as auth_deps

        app = FastAPI()
        app.include_router(vr.validation_router)
        app.include_router(vr.notifications_router)

        orig_v, orig_n, orig_t = vr._validation_store_override, vr._notification_store_override, vr._telegram_client_override
        orig_ver, orig_mem = auth_deps._token_verifier_override, auth_deps._membership_checker_override
        orig_tg_secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET")
        os.environ["TELEGRAM_WEBHOOK_SECRET"] = "test-webhook-secret"
        vr._validation_store_override = self.vstore
        vr._notification_store_override = self.nstore
        vr._telegram_client_override = TelegramDeliveryClient(bot_token="")
        auth_deps._token_verifier_override = lambda tok: "founder-1" if tok == "founder-tok" else None
        auth_deps._membership_checker_override = lambda uid, ws: uid == "founder-1" and ws == "synthetic-demo"
        try:
            client = TestClient(app, headers={"Authorization": "Bearer founder-tok"})
            # Create validation experiment
            rt = client.post("/api/validation/tests", json={
                "hypothesis": "Studios pay for zero-login client approvals",
                "interview_notes": "Consented note",
                "buyer_commitment": "interest",
                "consent_confirmed": True,
            })
            self.assertEqual(rt.status_code, 200)
            tid = rt.json()["id"]

            rd = client.post(f"/api/validation/tests/{tid}/decision", json={
                "decision": "iterate",
                "rationale": "Test pricing tier first",
            })
            self.assertEqual(rd.status_code, 200)
            self.assertEqual(len(rd.json()["decision_history"]), 2)

            # Link Telegram with one-time code, disable quiet hours, enqueue twice -> send once
            lc = client.post("/api/notifications/telegram/link-code", json={"user_id": "founder-1"})
            code = lc.json()["link_code"]
            wh = client.post(
                "/api/notifications/telegram/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"},
                json={"chat_id": "888", "user_id": "founder-1", "command_or_data": f"/start {code}"},
            )
            self.assertEqual(wh.status_code, 200)
            client.post("/api/notifications/preferences", json={
                "user_id": "founder-1", "enabled": True, "paused": False,
                "quiet_hours_start": None, "quiet_hours_end": None,
            })
            e1 = client.post("/api/notifications/enqueue", json={
                "user_id": "founder-1", "signal_key": "sig:design-approvals:1",
                "target_id": "c-1", "category": "buying_intent",
                "relevance": 95, "purchase_intent": 90,
                "summary_text": "Opportunity alert: Client approvals",
            })
            e2 = client.post("/api/notifications/enqueue", json={
                "user_id": "founder-1", "signal_key": "sig:design-approvals:1",
                "target_id": "c-1", "category": "buying_intent",
                "relevance": 95, "purchase_intent": 90,
                "summary_text": "Opportunity alert: Client approvals",
            })
            self.assertTrue(e1.json()["enqueued"])
            self.assertFalse(e2.json()["enqueued"])
            self.assertTrue(e2.json()["duplicate"])

            disp = client.post("/api/notifications/dispatch?user_id=founder-1")
            self.assertEqual(disp.status_code, 200)
            self.assertEqual(disp.json()["sent"], 1)
        finally:
            vr._validation_store_override = orig_v
            vr._notification_store_override = orig_n
            vr._telegram_client_override = orig_t
            auth_deps._token_verifier_override = orig_ver
            auth_deps._membership_checker_override = orig_mem
            if orig_tg_secret is None:
                os.environ.pop("TELEGRAM_WEBHOOK_SECRET", None)
            else:
                os.environ["TELEGRAM_WEBHOOK_SECRET"] = orig_tg_secret


if __name__ == "__main__":
    unittest.main()
