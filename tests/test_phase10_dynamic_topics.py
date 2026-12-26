"""Offline tests for Phase 10: dynamic per-user / multi-topic tracking."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.auth_deps as auth_deps
import backend.intelligence_router as intel_router
import backend.intelligence_scheduler as intel_sched
from backend.intelligence.cluster_store import InMemoryClusterStore
from backend.intelligence.score_store import InMemoryScoreStore
from backend.intelligence.topic_store import (
    InMemoryTopicStore,
    ProjectTopicRecord,
    slugify_project_id,
)
from backend.sources.observation_store import InMemoryObservationStore


def test_slugify_project_id():
    assert slugify_project_id("Invoice Chasing!") == "invoice-chasing"
    assert slugify_project_id("  CRM / Migration (2026) ") == "crm-migration-2026"
    assert slugify_project_id("!!!").startswith("topic-")


def test_topics_crud_and_workspace_rbac(monkeypatch):
    app = FastAPI()
    app.include_router(intel_router.router)
    client = TestClient(app)

    store = InMemoryTopicStore()
    monkeypatch.setattr(intel_router, "_topic_store_override", store)
    monkeypatch.setattr(auth_deps, "_token_verifier_override", lambda tok: "user-a" if tok == "tok-a" else "user-b")
    monkeypatch.setattr(
        auth_deps,
        "_membership_checker_override",
        lambda uid, ws: (uid == "user-a" and ws == "ws-a") or (uid == "user-b" and ws == "ws-b"),
    )

    # Unauthenticated blocked
    assert client.get("/api/intelligence/topics?workspace_id=ws-a").status_code == 401

    # User A creates two different niches in ws-a
    h_a = {"Authorization": "Bearer tok-a"}
    h_b = {"Authorization": "Bearer tok-b"}
    r1 = client.post(
        "/api/intelligence/topics",
        headers=h_a,
        json={"workspace_id": "ws-a", "query": "Invoice Chasing", "se_site": "freelancing"},
    )
    assert r1.status_code == 200
    t1 = r1.json()
    assert t1["project_id"] == "invoice-chasing"
    assert t1["se_site"] == "freelancing"

    r2 = client.post(
        "/api/intelligence/topics",
        headers=h_a,
        json={"workspace_id": "ws-a", "query": "Flaky Tests", "se_site": "softwareengineering"},
    )
    assert r2.status_code == 200
    t2 = r2.json()

    # Cross-workspace isolation: User B cannot read, pause, or delete User A's topics
    assert client.get("/api/intelligence/topics?workspace_id=ws-a", headers=h_b).status_code == 403
    assert client.patch(f"/api/intelligence/topics/{t1['id']}", headers=h_b, json={"enabled": False}).status_code == 403
    assert client.delete(f"/api/intelligence/topics/{t1['id']}", headers=h_b).status_code == 403

    # User A pauses Topic 1 and switches focus to Topic 2
    patched = client.patch(f"/api/intelligence/topics/{t1['id']}", headers=h_a, json={"enabled": False})
    assert patched.status_code == 200
    assert patched.json()["enabled"] is False

    listed = client.get("/api/intelligence/topics?workspace_id=ws-a", headers=h_a)
    assert listed.status_code == 200
    assert listed.json()["count"] == 2

    deleted = client.delete(f"/api/intelligence/topics/{t2['id']}", headers=h_a)
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True


def test_scheduler_loops_only_enabled_topics(monkeypatch):
    t_store = InMemoryTopicStore()
    t1 = t_store.upsert_topic(
        ProjectTopicRecord(workspace_id="ws-a", project_id="invoice-chasing", query="invoice chasing", se_site="freelancing", enabled=True)
    )
    t_paused = t_store.upsert_topic(
        ProjectTopicRecord(workspace_id="ws-a", project_id="old-topic", query="old topic", se_site="pm", enabled=False)
    )
    t2 = t_store.upsert_topic(
        ProjectTopicRecord(workspace_id="ws-b", project_id="flaky-tests", query="flaky tests", se_site="softwareengineering", enabled=True)
    )

    seen_calls: list[tuple[str, str, str, str]] = []

    def _fake_one_target(**kwargs):
        seen_calls.append((kwargs["workspace_id"], kwargs["project_id"], kwargs["query"], kwargs["se_site"]))
        return {
            "workspace_id": kwargs["workspace_id"],
            "project_id": kwargs["project_id"],
            "query": kwargs["query"],
            "status": "ok",
            "hn_inserted": 1,
            "se_inserted": 2,
            "scored": 3,
            "failed_retryable": 0,
            "clusters_rebuilt": 1,
            "errors": [],
        }

    monkeypatch.setattr(intel_sched, "_run_one_target", _fake_one_target)

    res = intel_sched.run_intelligence_refresh(
        topic_store=t_store,
        obs_store=InMemoryObservationStore(),
        score_store=InMemoryScoreStore(),
        cluster_store=InMemoryClusterStore(),
        sleep_seconds=0.0,
    )
    assert res["status"] == "ok"
    assert res["topics_scanned"] == 2
    assert res["hn_inserted"] == 2
    assert res["se_inserted"] == 4
    assert res["scored"] == 6
    assert res["clusters_rebuilt"] == 2
    assert seen_calls == [
        ("ws-a", "invoice-chasing", "invoice chasing", "freelancing"),
        ("ws-b", "flaky-tests", "flaky tests", "softwareengineering"),
    ]
    assert t_store.get_topic(t1.id).last_status == "ok"
    assert t_store.get_topic(t2.id).last_status == "ok"
    assert t_store.get_topic(t_paused.id).last_status == "never"


def test_dynamic_cluster_title_and_auto_alert_dispatch():
    from datetime import datetime, timezone
    from backend.intelligence.clustering import ProblemClusterRecord, _derive_issue_statement
    from backend.notifications.telegram_service import (
        InMemoryNotificationStore,
        NotificationPreferences,
        TelegramDeliveryClient,
        auto_enqueue_and_dispatch_cluster_alerts,
    )

    # Dynamic niche title overrides generic/project-matching topic slugs
    assert (
        _derive_issue_statement([], "invoice_chasing", project_label="invoice chasing", project_id="invoice-chasing")
        == "Recurring friction around invoice chasing"
    )
    assert (
        _derive_issue_statement([], "general_discussion", project_label="flaky tests", project_id="flaky-tests")
        == "Recurring friction around flaky tests"
    )

    # Auto-enqueue & dispatch sends once and dedupes on repeated rebuilds
    nstore = InMemoryNotificationStore()
    nstore.upsert_preferences(
        NotificationPreferences(
            user_id="u1",
            workspace_id="ws-a",
            enabled=True,
            paused=False,
            telegram_chat_id="12345",
            quiet_hours_start=None,
            quiet_hours_end=None,
        )
    )
    cluster = ProblemClusterRecord(
        id="cl-1",
        workspace_id="ws-a",
        project_id="invoice-chasing",
        cluster_key="topic:invoice_chasing",
        issue_statement="Recurring friction around invoice chasing",
        independent_count=4,
        duplicate_count=0,
        counterevidence_count=0,
        avg_relevance=90,
        avg_pain_severity=80,
        avg_urgency=70,
        avg_purchase_intent=85,
        evidence_strength="strong",
        freshness_status="fresh",
        mentioned_alternatives=["spreadsheets"],
    )
    client = TelegramDeliveryClient(bot_token="")
    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    first = auto_enqueue_and_dispatch_cluster_alerts([cluster], workspace_id="ws-a", notif_store=nstore, telegram_client=client, now=now)
    second = auto_enqueue_and_dispatch_cluster_alerts([cluster], workspace_id="ws-a", notif_store=nstore, telegram_client=client, now=now)
    assert first["enqueued"] == 1 and first["sent"] == 1
    assert second["enqueued"] == 0 and second["sent"] == 0

