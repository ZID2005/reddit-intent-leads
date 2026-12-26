"""FastAPI routers for Phase 4 (Validation Workspace + Opt-in Telegram Alerts)."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.auth_deps import (
    assert_same_user,
    enforce_workspace_access,
    require_admin_or_verified_user,
    verify_telegram_webhook_secret,
)

from backend.notifications.telegram_service import (
    LINK_CODE_TTL_MINUTES,
    NotificationFrequency,
    NotificationOutboxItem,
    NotificationPreferences,
    NotificationStore,
    OutboxStatus,
    SupabaseNotificationStore,
    TelegramDeliveryClient,
    dispatch_pending_outbox,
    format_opportunity_alert_html,
    generate_link_code,
    handle_telegram_callback,
    hash_link_code,
    matches_preferences,
)
from backend.sources.schema import utc_now
from backend.validation.models import (
    BuyerCommitment,
    DecisionState,
    FeedbackAction,
    FeedbackRecord,
    TestConfidence,
    TestType,
    UserFeedbackTarget,
    ValidationTestRecord,
)
from backend.validation.store import SupabaseValidationStore, ValidationStore

logger = logging.getLogger(__name__)

validation_router = APIRouter(prefix="/api/validation", tags=["Validation v2"])
notifications_router = APIRouter(prefix="/api/notifications", tags=["Notifications v2"])

# Injectable overrides for 100% offline tests
_validation_store_override: ValidationStore | None = None
_notification_store_override: NotificationStore | None = None
_telegram_client_override: TelegramDeliveryClient | None = None


def _get_validation_store() -> ValidationStore:
    return _validation_store_override or SupabaseValidationStore()


def _get_notification_store() -> NotificationStore:
    return _notification_store_override or SupabaseNotificationStore()


def _get_telegram_client() -> TelegramDeliveryClient:
    return _telegram_client_override or TelegramDeliveryClient()


# ── Validation endpoints ───────────────────────────────────────────────────

class CreateTestRequest(BaseModel):
    workspace_id: str = "synthetic-demo"
    project_id: str = "design-approvals"
    cluster_id: Optional[str] = None
    hypothesis: str = Field(min_length=3, max_length=600)
    test_type: TestType = TestType.INTERVIEW
    interview_notes: str = ""
    buyer_commitment: BuyerCommitment = BuyerCommitment.NONE
    next_test: Optional[str] = None
    confidence: TestConfidence = TestConfidence.LOW
    consent_confirmed: bool = True


class DecisionUpdateRequest(BaseModel):
    decision: DecisionState
    confidence: Optional[TestConfidence] = None
    buyer_commitment: Optional[BuyerCommitment] = None
    interview_notes: Optional[str] = None
    next_test: Optional[str] = None
    rationale: str = ""


class FeedbackRequest(BaseModel):
    workspace_id: str = "synthetic-demo"
    user_id: str = Field(min_length=1)
    target_type: UserFeedbackTarget
    target_id: str = Field(min_length=1)
    action: FeedbackAction
    note: Optional[str] = None
    idempotency_key: Optional[str] = None


@validation_router.get("/tests")
def list_validation_tests(
    workspace_id: str = Query("synthetic-demo"),
    project_id: str = Query("design-approvals"),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, workspace_id)
    items = _get_validation_store().list_tests(workspace_id=workspace_id, project_id=project_id)
    return {"count": len(items), "items": [t.model_dump(mode="json") for t in items]}


@validation_router.post("/tests")
def create_validation_test(
    body: CreateTestRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    enforce_workspace_access(auth_user, body.workspace_id)
    try:
        rec = ValidationTestRecord(
            workspace_id=body.workspace_id,
            project_id=body.project_id,
            cluster_id=body.cluster_id,
            hypothesis=body.hypothesis,
            test_type=body.test_type,
            interview_notes=body.interview_notes,
            buyer_commitment=body.buyer_commitment,
            next_test=body.next_test,
            confidence=body.confidence,
            consent_confirmed=body.consent_confirmed,
        )
        saved = _get_validation_store().create_test(rec)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return saved.model_dump(mode="json")


@validation_router.post("/tests/{test_id}/decision")
def update_test_decision(
    test_id: str,
    body: DecisionUpdateRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    store = _get_validation_store()
    existing = store.get_test(test_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Validation test not found.")
    enforce_workspace_access(auth_user, existing.workspace_id)
    updated = store.record_decision(
        test_id,
        decision=body.decision,
        confidence=body.confidence,
        buyer_commitment=body.buyer_commitment,
        interview_notes=body.interview_notes,
        next_test=body.next_test,
        rationale=body.rationale,
    )
    return updated.model_dump(mode="json")


@validation_router.post("/feedback")
def submit_feedback(
    body: FeedbackRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    assert_same_user(auth_user, body.user_id)
    enforce_workspace_access(auth_user, body.workspace_id)
    fb = FeedbackRecord(
        workspace_id=body.workspace_id,
        user_id=body.user_id,
        target_type=body.target_type,
        target_id=body.target_id,
        action=body.action,
        note=body.note,
        idempotency_key=body.idempotency_key,
    )
    saved, created = _get_validation_store().record_feedback(fb)
    return {"created": created, "feedback": saved.model_dump(mode="json")}


# ── Notification endpoints ─────────────────────────────────────────────────

class PreferencesRequest(BaseModel):
    user_id: str = Field(min_length=1)
    workspace_id: str = "synthetic-demo"
    enabled: bool = False
    paused: bool = False
    opt_in_categories: list[str] = Field(default_factory=lambda: ["buying_intent", "pain_point"])
    min_relevance: int = Field(default=60, ge=0, le=100)
    min_purchase_intent: int = Field(default=50, ge=0, le=100)
    frequency: NotificationFrequency = NotificationFrequency.DAILY
    timezone: str = "UTC"
    quiet_hours_start: Optional[int] = Field(default=22, ge=0, le=23)
    quiet_hours_end: Optional[int] = Field(default=7, ge=0, le=23)


class LinkCodeRequest(BaseModel):
    user_id: str = Field(min_length=1)
    workspace_id: str = "synthetic-demo"


class EnqueueAlertRequest(BaseModel):
    user_id: str
    workspace_id: str = "synthetic-demo"
    signal_key: str
    target_type: str = "cluster"
    target_id: str
    category: str = "buying_intent"
    relevance: Optional[int] = 80
    purchase_intent: Optional[int] = 80
    summary_text: str
    dashboard_url: Optional[str] = None


class TelegramWebhookRequest(BaseModel):
    chat_id: str
    user_id: Optional[str] = None
    command_or_data: str
    update_id: Optional[str] = None


@notifications_router.get("/preferences")
def get_preferences(
    user_id: str = Query(...),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    assert_same_user(auth_user, user_id)
    prefs = _get_notification_store().get_preferences(user_id)
    if prefs is None:
        return NotificationPreferences(user_id=user_id).to_public_dict()
    return prefs.to_public_dict()


@notifications_router.post("/preferences")
def save_preferences(
    body: PreferencesRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    assert_same_user(auth_user, body.user_id)
    enforce_workspace_access(auth_user, body.workspace_id)
    store = _get_notification_store()
    existing = store.get_preferences(body.user_id)
    prefs = existing or NotificationPreferences(user_id=body.user_id, workspace_id=body.workspace_id)
    prefs.workspace_id = body.workspace_id
    prefs.enabled = body.enabled
    prefs.paused = body.paused
    prefs.opt_in_categories = body.opt_in_categories
    prefs.min_relevance = body.min_relevance
    prefs.min_purchase_intent = body.min_purchase_intent
    prefs.frequency = body.frequency
    prefs.timezone = body.timezone
    prefs.quiet_hours_start = body.quiet_hours_start
    prefs.quiet_hours_end = body.quiet_hours_end
    saved = store.upsert_preferences(prefs)
    return saved.to_public_dict()


@notifications_router.post("/telegram/link-code")
def create_link_code(
    body: LinkCodeRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    assert_same_user(auth_user, body.user_id)
    enforce_workspace_access(auth_user, body.workspace_id)
    store = _get_notification_store()
    prefs = store.get_preferences(body.user_id) or NotificationPreferences(
        user_id=body.user_id, workspace_id=body.workspace_id
    )
    code = generate_link_code()
    expires = utc_now() + timedelta(minutes=LINK_CODE_TTL_MINUTES)
    prefs.link_code_hash = hash_link_code(code)
    prefs.link_code_expires_at = expires
    store.upsert_preferences(prefs)
    return {
        "link_code": code,
        "command": f"/start {code}",
        "expires_at": expires.isoformat(),
    }


@notifications_router.post("/enqueue")
def enqueue_alert(
    body: EnqueueAlertRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    assert_same_user(auth_user, body.user_id)
    enforce_workspace_access(auth_user, body.workspace_id)
    store = _get_notification_store()
    prefs = store.get_preferences(body.user_id)
    if prefs is None or not matches_preferences(
        prefs,
        category=body.category,
        relevance=body.relevance,
        purchase_intent=body.purchase_intent,
    ):
        return {"enqueued": False, "reason": "preferences_not_matched_or_not_linked"}

    item = NotificationOutboxItem(
        workspace_id=body.workspace_id,
        user_id=body.user_id,
        signal_key=body.signal_key,
        target_type=body.target_type,
        target_id=body.target_id,
        summary_text=body.summary_text,
        dashboard_url=body.dashboard_url,
        status=OutboxStatus.PENDING,
    )
    saved, created = store.enqueue_outbox(item)
    return {"enqueued": created, "duplicate": not created, "item": saved.model_dump(mode="json")}


@notifications_router.post("/dispatch")
def dispatch_alerts(
    user_id: Optional[str] = Query(None),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, int]:
    if user_id:
        assert_same_user(auth_user, user_id)
    target_user = user_id or (None if auth_user == "admin_key" else auth_user)
    return dispatch_pending_outbox(
        _get_notification_store(),
        _get_telegram_client(),
        user_id=target_user,
    )


@notifications_router.get("/outbox")
def list_outbox(
    user_id: Optional[str] = Query(None),
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    if user_id:
        assert_same_user(auth_user, user_id)
    target_user = user_id or (None if auth_user == "admin_key" else auth_user)
    items = _get_notification_store().list_outbox(user_id=target_user)
    return {"count": len(items), "items": [i.model_dump(mode="json") for i in items]}


@notifications_router.get("/telegram/status")
def telegram_bot_status() -> dict[str, Any]:
    from backend.notifications.telegram_poller import TELEGRAM_POLLER

    return TELEGRAM_POLLER.snapshot()


class TestAlertRequest(BaseModel):
    user_id: str = Field(min_length=1)
    workspace_id: str = "synthetic-demo"
    project_id: str = "design-approvals"


@notifications_router.post("/test-alert")
def send_test_alert(
    body: TestAlertRequest,
    auth_user: str = Depends(require_admin_or_verified_user),
) -> dict[str, Any]:
    """Send one redesigned HTML Opportunity Alert card straight to the user's linked Telegram."""
    assert_same_user(auth_user, body.user_id)
    enforce_workspace_access(auth_user, body.workspace_id)
    prefs = _get_notification_store().get_preferences(body.user_id)
    if prefs is None or not prefs.telegram_chat_id:
        raise HTTPException(status_code=400, detail="Link your Telegram chat first.")

    # Use top real cluster if available so the test card shows live SignalRadar data
    cluster_id = "test-preview"
    card_html = format_opportunity_alert_html(
        title="SignalRadar Test Opportunity",
        project_id=body.project_id,
        strength="strong",
        freshness="fresh",
        independent_count=8,
        duplicate_count=1,
        counterevidence_count=1,
        relevance=94,
        pain=78,
        urgency=75,
        purchase_intent=88,
        alternatives=["Figma", "Asana", "email", "Frame.io"],
        header="Redesigned live test card",
    )
    try:
        from backend.intelligence.cluster_store import SupabaseClusterStore

        clusters = SupabaseClusterStore().list_clusters(
            workspace_id=body.workspace_id, project_id=body.project_id
        )
        if clusters:
            c = clusters[0]
            cluster_id = c.id
            card_html = format_opportunity_alert_html(
                title=c.issue_statement,
                project_id=c.project_id,
                strength=str(c.evidence_strength.value if hasattr(c.evidence_strength, "value") else c.evidence_strength),
                freshness=str(c.freshness_status.value if hasattr(c.freshness_status, "value") else c.freshness_status),
                independent_count=int(getattr(c, "independent_count", 0) or 0),
                duplicate_count=int(getattr(c, "duplicate_count", 0) or 0),
                counterevidence_count=int(getattr(c, "counterevidence_count", 0) or 0),
                relevance=c.avg_relevance,
                pain=c.avg_pain_severity,
                urgency=c.avg_urgency,
                purchase_intent=c.avg_purchase_intent,
                alternatives=list(c.mentioned_alternatives or []),
                header="Redesigned SignalRadar Alert",
            )
    except Exception as exc:
        logger.warning("Using fallback test card (cluster lookup skipped): %s", exc)

    ok, msg_id, _retry, err = _get_telegram_client().send_message(
        prefs.telegram_chat_id,
        card_html,
        target_type="cluster",
        target_id=cluster_id,
        parse_mode="HTML",
    )
    if not ok:
        raise HTTPException(status_code=502, detail=err or "Telegram send failed.")
    return {"sent": True, "message_id": msg_id, "cluster_id": cluster_id}


@notifications_router.post("/telegram/webhook", dependencies=[Depends(verify_telegram_webhook_secret)])
def telegram_webhook(body: TelegramWebhookRequest) -> dict[str, Any]:
    cluster_store = None
    try:
        from backend.intelligence.cluster_store import SupabaseClusterStore

        cluster_store = SupabaseClusterStore()
    except Exception:
        pass
    return handle_telegram_callback(
        _get_notification_store(),
        _get_validation_store(),
        chat_id=body.chat_id,
        user_id=body.user_id,
        command_or_data=body.command_or_data,
        update_id=body.update_id,
        cluster_store=cluster_store,
    )
