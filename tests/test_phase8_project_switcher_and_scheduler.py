"""Offline tests for the /intelligence project switcher and multi-source APScheduler job."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.auth_deps as auth_deps
import backend.intelligence_router as intel_router
from backend.intelligence.cluster_store import InMemoryClusterStore
from backend.intelligence.schema import (
    EvidenceQuality,
    EvidenceRef,
    SignalCategoryV2,
    SignalScoreRecord,
)
from backend.intelligence.score_store import InMemoryScoreStore
from backend.intelligence.scorer_v2 import ScoringResult
from backend.intelligence.topic_store import InMemoryTopicStore
from backend.intelligence_scheduler import INTELLIGENCE_STATE, run_intelligence_refresh
from backend.notifications.telegram_service import InMemoryNotificationStore, TelegramDeliveryClient
from backend.scheduler import app as scheduler_app
from backend.sources.hn_adapter import SourceFetchError
from backend.sources.observation_store import InMemoryObservationStore
from backend.sources.schema import (
    AccessScope,
    CanonicalObservation,
    ConnectionStatus,
    PermissionStatus,
    SourceType,
)


def _make_obs(source_type: SourceType, ext_id: str, title: str, body: str) -> CanonicalObservation:
    return CanonicalObservation(
        workspace_id="ws-a",
        project_id="proj-a",
        source_type=source_type,
        external_id=ext_id,
        source_url_or_ref=f"https://example.com/{ext_id}",
        access_scope=AccessScope.PUBLIC_AUTHORIZED,
        title=title,
        body=body,
        published_at=datetime.now(timezone.utc),
    )


class _FakeAdapter:
    permission_status = PermissionStatus.APPROVED

    def __init__(self, name: str, items: list[CanonicalObservation], cursor: str, error: Exception | None = None):
        self.connection_name = name
        self._items = items
        self._cursor = cursor
        self._error = error
        self.seen_cursors: list[str | None] = []

    def collect(self, *, workspace_id: str, project_id: str, cursor: str | None = None, limit: int = 5):
        self.seen_cursors.append(cursor)
        if self._error is not None:
            raise self._error
        return self._items[:limit], self._cursor, []


def _fake_scorer(obs: CanonicalObservation, run_id: str) -> ScoringResult:
    quote = obs.body[:30]
    score = SignalScoreRecord(
        workspace_id=obs.workspace_id,
        observation_id=obs.id,
        analysis_run_id=run_id,
        model_name="fake-model",
        prompt_version="v2.0.0",
        primary_category=SignalCategoryV2.PAIN_POINT,
        relevance_score=90,
        pain_severity_score=80,
        evidence_quality=EvidenceQuality.HIGH,
        confidence=0.9,
        rationale="Recurring workflow bottleneck around client approvals.",
        mentioned_alternatives=["email"],
    )
    ref = EvidenceRef(
        signal_score_id=score.id,
        observation_id=obs.id,
        dimension="pain_severity",
        quote_text=quote,
        char_start=0,
        char_end=len(quote),
    )
    return ScoringResult(score=score, evidence_refs=[ref], prompt_tokens=100, completion_tokens=50)


def test_list_projects_endpoint_auth_and_counts(monkeypatch):
    app = FastAPI()
    app.include_router(intel_router.router)
    client = TestClient(app)

    monkeypatch.setattr(intel_router, "_projects_loader_override", lambda ws: [
        {"project_id": "design-approvals", "observations": 10, "clusters": 1},
        {"project_id": "se-live-pilot", "observations": 5, "clusters": 1},
    ])
    monkeypatch.setattr(auth_deps, "_membership_checker_override", lambda u, ws: ws == "ws-a")

    # Unauthenticated request must return 401
    unauth = client.get("/api/intelligence/projects?workspace_id=ws-a")
    assert unauth.status_code == 401

    # Admin key bypasses membership check and gets sorted project list
    monkeypatch.setenv("SCHEDULER_ADMIN_KEY", "test-admin-secret")
    resp = client.get(
        "/api/intelligence/projects?workspace_id=ws-a",
        headers={"X-Admin-Key": "test-admin-secret"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 2
    assert body["items"][0]["project_id"] == "design-approvals"
    assert body["items"][1]["clusters"] == 1


def test_run_intelligence_refresh_fetches_scores_clusters_and_handles_partial_error():
    obs_store = InMemoryObservationStore()
    score_store = InMemoryScoreStore()
    cluster_store = InMemoryClusterStore()

    hn_obs = _make_obs(
        SourceType.HACKER_NEWS,
        "hn-1",
        "Client approval chaos",
        "Our design team loses hours every week chasing client approval emails.",
    )
    se_obs = _make_obs(
        SourceType.STACK_EXCHANGE,
        "se-1",
        "Agency client approval workflow",
        "Struggling with client approval bottlenecks and version tracking every sprint.",
    )
    hn = _FakeAdapter("hn:client_approval", [hn_obs], cursor="1001")
    se = _FakeAdapter("se:pm:client_approval", [se_obs], cursor="2002")

    def _bundle_loader(ws: str, proj: str):
        obs_list = [
            o for o in obs_store._by_id.values()
            if o.workspace_id == ws and o.project_id == proj
        ]
        scores_by_obs = {}
        refs_by_score = {}
        for o in obs_list:
            sc_list = score_store.list_scores_for_observation(o.id)
            if sc_list:
                latest = sc_list[-1]
                scores_by_obs[o.id] = latest
                refs_by_score[latest.id] = score_store.list_evidence_for_score(latest.id)
        return obs_list, scores_by_obs, refs_by_score

    result = run_intelligence_refresh(
        workspace_id="ws-a",
        project_id="proj-a",
        query="client approval",
        se_site="pm",
        fetch_limit=5,
        score_limit=5,
        sleep_seconds=0.0,
        obs_store=obs_store,
        score_store=score_store,
        cluster_store=cluster_store,
        hn_adapter=hn,
        se_adapter=se,
        scorer_fn=_fake_scorer,
        bundle_loader=_bundle_loader,
        topic_store=InMemoryTopicStore(),
        notif_store=InMemoryNotificationStore(),
        telegram_client=TelegramDeliveryClient(bot_token=""),
    )
    assert result["status"] == "ok"
    assert result["hn_inserted"] == 1
    assert result["se_inserted"] == 1
    assert result["scored"] == 2
    assert result["clusters_rebuilt"] >= 1
    assert hn.seen_cursors == [None]
    assert se.seen_cursors == [None]

    # Second run passes saved cursors and survives a single-source failure cleanly.
    failing_se = _FakeAdapter(
        "se:pm:client_approval",
        [],
        cursor="2002",
        error=SourceFetchError("rate limited", connection_status=ConnectionStatus.RATE_LIMITED),
    )
    hn2 = _FakeAdapter("hn:client_approval", [], cursor="1001")
    result2 = run_intelligence_refresh(
        workspace_id="ws-a",
        project_id="proj-a",
        query="client approval",
        se_site="pm",
        fetch_limit=5,
        score_limit=5,
        sleep_seconds=0.0,
        obs_store=obs_store,
        score_store=score_store,
        cluster_store=cluster_store,
        hn_adapter=hn2,
        se_adapter=failing_se,
        scorer_fn=_fake_scorer,
        bundle_loader=_bundle_loader,
        topic_store=InMemoryTopicStore(),
        notif_store=InMemoryNotificationStore(),
        telegram_client=TelegramDeliveryClient(bot_token=""),
    )
    assert result2["status"] == "partial"
    assert hn2.seen_cursors == ["1001"]
    assert failing_se.seen_cursors == ["2002"]
    assert INTELLIGENCE_STATE.last_status == "partial"


def test_scheduler_intelligence_endpoints_auth_and_validation(monkeypatch):
    client = TestClient(scheduler_app)
    status_resp = client.get("/api/scheduler/intelligence/status")
    assert status_resp.status_code == 200
    assert "interval_hours" in status_resp.json()
    assert "enabled" in status_resp.json()

    assert client.post("/api/scheduler/intelligence/run").status_code == 401
    assert client.post(
        "/api/scheduler/intelligence/config",
        json={"interval_hours": 6, "enabled": True},
    ).status_code == 401

    monkeypatch.setenv("SCHEDULER_ADMIN_KEY", "test-admin-secret")
    bad = client.post(
        "/api/scheduler/intelligence/config",
        headers={"X-Admin-Key": "test-admin-secret"},
        json={"interval_hours": 7, "enabled": True},
    )
    assert bad.status_code == 422

    ok = client.post(
        "/api/scheduler/intelligence/config",
        headers={"X-Admin-Key": "test-admin-secret"},
        json={"interval_hours": 6, "enabled": True},
    )
    assert ok.status_code == 200
    assert ok.json()["interval_hours"] == 6
    assert ok.json()["enabled"] is True
