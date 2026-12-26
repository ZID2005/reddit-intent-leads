"""Offline tests for the redesigned Telegram bot cards, commands, and live poller."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.validation_router as validation_router
from backend.notifications.telegram_poller import process_telegram_update
from backend.notifications.telegram_service import (
    BOT_COMMANDS,
    InMemoryNotificationStore,
    NotificationOutboxItem,
    NotificationPreferences,
    OutboxStatus,
    TelegramDeliveryClient,
    build_alert_keyboard,
    format_opportunity_alert_html,
    generate_link_code,
    handle_telegram_callback,
    hash_link_code,
)
from backend.validation.store import InMemoryValidationStore


class _FakeClusterStore:
    def __init__(self, clusters=None):
        self.saved_calls: list[tuple[str, bool]] = []
        self._clusters = clusters or []

    def set_saved(self, cluster_id: str, is_saved: bool):
        self.saved_calls.append((cluster_id, is_saved))

    def list_clusters(self, workspace_id: str, project_id: str | None = None):
        return [c for c in self._clusters if c.workspace_id == workspace_id]


class _FakeTelegramClient(TelegramDeliveryClient):
    def __init__(self):
        super().__init__(bot_token="fake-token-for-unit-test")
        self.answers: list[tuple[str, str]] = []
        self.edits: list[tuple[str, int | str, dict]] = []
        self.replies: list[tuple[str, str, dict | None]] = []

    def answer_callback_query(self, callback_query_id: str, text: str, *, show_alert: bool = False) -> bool:
        self.answers.append((callback_query_id, text))
        return True

    def edit_message_reply_markup(self, chat_id: str, message_id: int | str, reply_markup: dict) -> bool:
        self.edits.append((chat_id, message_id, reply_markup))
        return True

    def send_plain_message(self, chat_id: str, text: str, *, parse_mode: str = "HTML", reply_markup=None) -> bool:
        self.replies.append((chat_id, text, reply_markup))
        return True


def test_format_opportunity_alert_html_escapes_and_uses_code_pills():
    rendered = format_opportunity_alert_html(
        title="Client approvals <script>alert(1)</script>",
        project_id="design-approvals",
        strength="strong",
        freshness="fresh",
        independent_count=8,
        duplicate_count=1,
        counterevidence_count=1,
        relevance=94,
        pain=78,
        urgency=75,
        purchase_intent=88,
        alternatives=["Figma", "Frame.io"],
        top_quote="We lose 4-5 hours every week.",
    )
    assert "<script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "<code>Frame.io</code>" in rendered
    assert "<b>STRONG</b>" in rendered
    assert "█████████░" in rendered
    assert "<blockquote>" in rendered


def test_build_alert_keyboard_stateful_labels_and_localhost_guard():
    default_kb = build_alert_keyboard(target_id="c1", dashboard_url="http://localhost:5173/intelligence")
    flat_default = [btn["text"] for row in default_kb["inline_keyboard"] for btn in row]
    assert "⭐ Save" in flat_default
    assert "📊 Status" in flat_default
    assert "🔎 Open evidence" not in flat_default

    saved_kb = build_alert_keyboard(target_id="c1", saved=True, paused=True, dashboard_url="https://app.example.com/opp/c1")
    flat_saved = [btn["text"] for row in saved_kb["inline_keyboard"] for btn in row]
    assert "✅ Saved" in flat_saved
    assert "🔎 Open evidence" in flat_saved
    assert "▶ Resume alerts" in flat_saved


def test_link_code_works_without_user_id_and_commands_work():
    nstore = InMemoryNotificationStore()
    vstore = InMemoryValidationStore()
    fake_cluster = SimpleNamespace(
        workspace_id="synthetic-demo",
        project_id="design-approvals",
        issue_statement="Recurring friction around client approvals",
        evidence_strength="strong",
        freshness_status="fresh",
        avg_relevance=94,
        avg_pain_severity=78,
        is_saved=True,
    )
    cstore = _FakeClusterStore([fake_cluster])

    code = generate_link_code()
    nstore.upsert_preferences(
        NotificationPreferences(
            user_id="user-1",
            workspace_id="synthetic-demo",
            link_code_hash=hash_link_code(code),
            link_code_expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
    )

    # Telegram itself never passes user_id in incoming /start <CODE> updates
    linked = handle_telegram_callback(
        nstore, vstore, chat_id="999", command_or_data=f"/start {code}", cluster_store=cstore
    )
    assert linked["ok"] is True
    assert linked["action"] == "linked"
    assert linked["user_id"] == "user-1"
    assert "Connected to SignalRadar 2.0" in linked["reply_html"]

    # Seed one sent alert so /status shows count=1
    nstore.enqueue_outbox(
        NotificationOutboxItem(
            workspace_id="synthetic-demo",
            user_id="user-1",
            signal_key="sig-1",
            target_id="c1",
            summary_text="Test alert",
            status=OutboxStatus.SENT,
        )
    )

    status = handle_telegram_callback(nstore, vstore, chat_id="999", command_or_data="/status", cluster_store=cstore)
    assert status["action"] == "status"
    assert "Alerts delivered: <code>1</code>" in status["reply_html"]

    digest = handle_telegram_callback(nstore, vstore, chat_id="999", command_or_data="/digest", cluster_store=cstore)
    assert digest["action"] == "digest"
    assert "Recurring friction around client approvals" in digest["reply_html"]

    help_res = handle_telegram_callback(nstore, vstore, chat_id="999", command_or_data="/help")
    assert help_res["action"] == "help"
    assert "/digest" in help_res["reply_html"]

    paused = handle_telegram_callback(nstore, vstore, chat_id="999", command_or_data="/pause")
    assert paused["action"] == "paused" and paused["paused"] is True

    resumed = handle_telegram_callback(nstore, vstore, chat_id="999", command_or_data="/resume")
    assert resumed["action"] == "resumed" and resumed["paused"] is False

    stopped = handle_telegram_callback(nstore, vstore, chat_id="999", command_or_data="/stop")
    assert stopped["action"] == "unlinked"


def test_poller_answers_callback_edits_markup_and_syncs_cluster_saved():
    nstore = InMemoryNotificationStore()
    vstore = InMemoryValidationStore()
    cstore = _FakeClusterStore()
    client = _FakeTelegramClient()

    nstore.upsert_preferences(
        NotificationPreferences(
            user_id="user-1",
            workspace_id="synthetic-demo",
            enabled=True,
            paused=False,
            telegram_chat_id="555",
        )
    )

    res = process_telegram_update(
        {
            "update_id": 42,
            "callback_query": {
                "id": "cb-123",
                "data": "save:cluster:cluster-abc",
                "message": {"message_id": 77, "chat": {"id": 555}},
            },
        },
        notif_store=nstore,
        validation_store=vstore,
        client=client,
        cluster_store=cstore,
    )
    assert res["ok"] is True
    assert res["cluster_synced"] is True
    assert cstore.saved_calls == [("cluster-abc", True)]
    assert client.answers == [("cb-123", "Saved to SignalRadar Opportunities!")]
    assert len(client.edits) == 1
    assert client.edits[0][0] == "555"
    assert client.edits[0][1] == 77
    edited_labels = [b["text"] for row in client.edits[0][2]["inline_keyboard"] for b in row]
    assert "✅ Saved" in edited_labels

    # Pause button updates markup in place to Resume alerts
    pause_res = process_telegram_update(
        {
            "update_id": 43,
            "callback_query": {
                "id": "cb-124",
                "data": "pause:alerts:all",
                "message": {
                    "message_id": 77,
                    "chat": {"id": 555},
                    "reply_markup": client.edits[0][2],
                },
            },
        },
        notif_store=nstore,
        validation_store=vstore,
        client=client,
        cluster_store=cstore,
    )
    assert pause_res["action"] == "paused"
    paused_labels = [b["text"] for row in client.edits[1][2]["inline_keyboard"] for b in row]
    assert "▶ Resume alerts" in paused_labels


def test_telegram_status_endpoint_and_bot_commands():
    app = FastAPI()
    app.include_router(validation_router.notifications_router)
    client = TestClient(app)
    resp = client.get("/api/notifications/telegram/status")
    assert resp.status_code == 200
    body = resp.json()
    assert "running" in body and "mode" in body
    cmds = {c["command"] for c in BOT_COMMANDS}
    assert {"status", "digest", "pause", "resume", "help", "stop"} == cmds
