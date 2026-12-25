"""Consent-based Telegram alerts, one-time account linking, quiet hours, and outbox.

Security & compliance guarantees:
  * Bot token stays strictly server-side (`TELEGRAM_BOT_TOKEN`).
  * Account linking uses a short-lived hashed one-time code — never secrets in chat.
  * Per-user/per-signal dedupe (`UNIQUE (user_id, signal_key)`) ensures at most one
    alert per signal per user.
  * Respects quiet hours, user timezone, pause state, `/stop`, and Telegram 429 retry_after.
  * Works cleanly in dry-run/mock mode when `TELEGRAM_BOT_TOKEN` is unset.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import requests
from pydantic import BaseModel, ConfigDict, Field

from backend.sources.schema import sanitize_error_message, utc_now
from backend.validation.models import FeedbackAction, FeedbackRecord, UserFeedbackTarget
from backend.validation.store import ValidationStore

logger = logging.getLogger(__name__)

PREFS_TABLE = "notification_preferences"
OUTBOX_TABLE = "notification_outbox"
LINK_CODE_TTL_MINUTES = 10


class NotificationFrequency(str, Enum):
    INSTANT = "instant"
    DAILY = "daily"
    WEEKLY = "weekly"


class OutboxStatus(str, Enum):
    PENDING = "pending"
    SENT = "sent"
    SKIPPED_QUIET_HOURS = "skipped_quiet_hours"
    SKIPPED_PAUSED = "skipped_paused"
    FAILED_RETRYABLE = "failed_retryable"
    FAILED_TERMINAL = "failed_terminal"


class NotificationPreferences(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    user_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = "default"
    enabled: bool = False
    paused: bool = False
    opt_in_categories: list[str] = Field(default_factory=lambda: ["buying_intent", "pain_point"])
    min_relevance: int = Field(default=60, ge=0, le=100)
    min_purchase_intent: int = Field(default=50, ge=0, le=100)
    frequency: NotificationFrequency = NotificationFrequency.DAILY
    timezone: str = "UTC"
    quiet_hours_start: int | None = Field(default=22, ge=0, le=23)
    quiet_hours_end: int | None = Field(default=7, ge=0, le=23)
    telegram_chat_id: str | None = None
    link_code_hash: str | None = None
    link_code_expires_at: datetime | None = None
    linked_at: datetime | None = None
    updated_at: datetime = Field(default_factory=utc_now)

    def to_db_row(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "workspace_id": self.workspace_id,
            "enabled": self.enabled,
            "paused": self.paused,
            "opt_in_categories": self.opt_in_categories,
            "min_relevance": self.min_relevance,
            "min_purchase_intent": self.min_purchase_intent,
            "frequency": self.frequency.value,
            "timezone": self.timezone,
            "quiet_hours_start": self.quiet_hours_start,
            "quiet_hours_end": self.quiet_hours_end,
            "telegram_chat_id": self.telegram_chat_id,
            "link_code_hash": self.link_code_hash,
            "link_code_expires_at": (
                self.link_code_expires_at.isoformat() if self.link_code_expires_at else None
            ),
            "linked_at": self.linked_at.isoformat() if self.linked_at else None,
            "updated_at": self.updated_at.isoformat(),
        }

    def to_public_dict(self) -> dict[str, Any]:
        """Return safe API view (never exposes link_code_hash)."""
        return {
            "user_id": self.user_id,
            "workspace_id": self.workspace_id,
            "enabled": self.enabled,
            "paused": self.paused,
            "opt_in_categories": self.opt_in_categories,
            "min_relevance": self.min_relevance,
            "min_purchase_intent": self.min_purchase_intent,
            "frequency": self.frequency.value,
            "timezone": self.timezone,
            "quiet_hours_start": self.quiet_hours_start,
            "quiet_hours_end": self.quiet_hours_end,
            "telegram_linked": bool(self.telegram_chat_id),
            "linked_at": self.linked_at.isoformat() if self.linked_at else None,
            "updated_at": self.updated_at.isoformat(),
        }


class NotificationOutboxItem(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    workspace_id: str = "default"
    user_id: str
    channel: str = "telegram"
    signal_key: str = Field(min_length=1, max_length=200)
    target_type: str = "cluster"
    target_id: str
    summary_text: str = Field(min_length=1, max_length=1500)
    dashboard_url: str | None = None
    digest_batch_id: str | None = None
    status: OutboxStatus = OutboxStatus.PENDING
    attempt_count: int = Field(default=0, ge=0)
    next_retry_at: datetime | None = None
    provider_message_id: str | None = None
    last_error: str | None = None
    delivered_at: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    def to_db_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "user_id": self.user_id,
            "channel": self.channel,
            "signal_key": self.signal_key,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "summary_text": self.summary_text,
            "dashboard_url": self.dashboard_url,
            "digest_batch_id": self.digest_batch_id,
            "status": self.status.value,
            "attempt_count": self.attempt_count,
            "next_retry_at": self.next_retry_at.isoformat() if self.next_retry_at else None,
            "provider_message_id": self.provider_message_id,
            "last_error": self.last_error,
            "delivered_at": self.delivered_at.isoformat() if self.delivered_at else None,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


def generate_link_code() -> str:
    """Generate a short-lived one-time alphanumeric linking code."""
    return secrets.token_hex(4).upper()


def hash_link_code(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode("utf-8")).hexdigest()


def is_in_quiet_hours(prefs: NotificationPreferences, now: datetime | None = None) -> bool:
    start = prefs.quiet_hours_start
    end = prefs.quiet_hours_end
    if start is None or end is None or start == end:
        return False
    ref = now or utc_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    try:
        local_hour = ref.astimezone(ZoneInfo(prefs.timezone)).hour
    except Exception:
        local_hour = ref.astimezone(timezone.utc).hour
    if start < end:
        return start <= local_hour < end
    # Wraps midnight (e.g., 22 -> 07)
    return local_hour >= start or local_hour < end


def matches_preferences(
    prefs: NotificationPreferences,
    *,
    category: str,
    relevance: int | None,
    purchase_intent: int | None,
) -> bool:
    if not prefs.enabled or prefs.paused or not prefs.telegram_chat_id:
        return False
    if prefs.opt_in_categories and category not in prefs.opt_in_categories:
        return False
    if relevance is not None and relevance < prefs.min_relevance:
        return False
    if purchase_intent is not None and purchase_intent < prefs.min_purchase_intent:
        return False
    return True


class NotificationStore(ABC):
    @abstractmethod
    def upsert_preferences(self, prefs: NotificationPreferences) -> NotificationPreferences:
        ...

    @abstractmethod
    def get_preferences(self, user_id: str) -> NotificationPreferences | None:
        ...

    @abstractmethod
    def find_by_chat_id(self, chat_id: str) -> NotificationPreferences | None:
        ...

    @abstractmethod
    def enqueue_outbox(self, item: NotificationOutboxItem) -> tuple[NotificationOutboxItem, bool]:
        """Insert idempotently on (user_id, signal_key). Returns (item, created_new)."""

    @abstractmethod
    def list_outbox(
        self,
        *,
        user_id: str | None = None,
        status: OutboxStatus | None = None,
    ) -> list[NotificationOutboxItem]:
        ...

    @abstractmethod
    def update_outbox_item(self, item: NotificationOutboxItem) -> NotificationOutboxItem:
        ...


class InMemoryNotificationStore(NotificationStore):
    def __init__(self) -> None:
        self._prefs: dict[str, NotificationPreferences] = {}
        self._outbox: dict[str, NotificationOutboxItem] = {}
        self._outbox_by_key: dict[tuple[str, str], str] = {}

    def upsert_preferences(self, prefs: NotificationPreferences) -> NotificationPreferences:
        copy = prefs.model_copy(deep=True)
        copy.updated_at = utc_now()
        self._prefs[copy.user_id] = copy
        return copy.model_copy(deep=True)

    def get_preferences(self, user_id: str) -> NotificationPreferences | None:
        p = self._prefs.get(user_id)
        return p.model_copy(deep=True) if p else None

    def find_by_chat_id(self, chat_id: str) -> NotificationPreferences | None:
        for p in self._prefs.values():
            if p.telegram_chat_id == str(chat_id):
                return p.model_copy(deep=True)
        return None

    def enqueue_outbox(self, item: NotificationOutboxItem) -> tuple[NotificationOutboxItem, bool]:
        key = (item.user_id, item.signal_key)
        if key in self._outbox_by_key:
            return self._outbox[self._outbox_by_key[key]].model_copy(deep=True), False
        copy = item.model_copy(deep=True)
        self._outbox[copy.id] = copy
        self._outbox_by_key[key] = copy.id
        return copy.model_copy(deep=True), True

    def list_outbox(
        self,
        *,
        user_id: str | None = None,
        status: OutboxStatus | None = None,
    ) -> list[NotificationOutboxItem]:
        items = []
        for it in self._outbox.values():
            if user_id and it.user_id != user_id:
                continue
            if status and it.status != status:
                continue
            items.append(it.model_copy(deep=True))
        items.sort(key=lambda i: i.created_at, reverse=True)
        return items

    def update_outbox_item(self, item: NotificationOutboxItem) -> NotificationOutboxItem:
        copy = item.model_copy(deep=True)
        copy.updated_at = utc_now()
        self._outbox[copy.id] = copy
        return copy.model_copy(deep=True)


class SupabaseNotificationStore(NotificationStore):
    def __init__(self, client: Any | None = None) -> None:
        if client is not None:
            self._client = client
            return
        from supabase import create_client
        from backend.config import SUPABASE_KEY, SUPABASE_URL

        if not SUPABASE_URL or not SUPABASE_KEY:
            raise ValueError("SUPABASE_URL and SUPABASE_KEY are required.")
        self._client = create_client(SUPABASE_URL, SUPABASE_KEY)

    def upsert_preferences(self, prefs: NotificationPreferences) -> NotificationPreferences:
        copy = prefs.model_copy(deep=True)
        copy.updated_at = utc_now()
        resp = (
            self._client.table(PREFS_TABLE)
            .upsert(copy.to_db_row(), on_conflict="user_id")
            .execute()
        )
        return NotificationPreferences.model_validate(resp.data[0]) if resp.data else copy

    def get_preferences(self, user_id: str) -> NotificationPreferences | None:
        resp = (
            self._client.table(PREFS_TABLE)
            .select("*")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        return NotificationPreferences.model_validate(resp.data[0]) if resp.data else None

    def find_by_chat_id(self, chat_id: str) -> NotificationPreferences | None:
        resp = (
            self._client.table(PREFS_TABLE)
            .select("*")
            .eq("telegram_chat_id", str(chat_id))
            .limit(1)
            .execute()
        )
        return NotificationPreferences.model_validate(resp.data[0]) if resp.data else None

    def enqueue_outbox(self, item: NotificationOutboxItem) -> tuple[NotificationOutboxItem, bool]:
        try:
            resp = self._client.table(OUTBOX_TABLE).insert(item.to_db_row()).execute()
            return (
                NotificationOutboxItem.model_validate(resp.data[0]) if resp.data else item,
                True,
            )
        except Exception as exc:
            msg = str(exc)
            if "23505" in msg or "duplicate key" in msg.lower():
                existing = (
                    self._client.table(OUTBOX_TABLE)
                    .select("*")
                    .eq("user_id", item.user_id)
                    .eq("signal_key", item.signal_key)
                    .limit(1)
                    .execute()
                )
                if existing.data:
                    return NotificationOutboxItem.model_validate(existing.data[0]), False
                return item, False
            raise

    def list_outbox(
        self,
        *,
        user_id: str | None = None,
        status: OutboxStatus | None = None,
    ) -> list[NotificationOutboxItem]:
        q = self._client.table(OUTBOX_TABLE).select("*")
        if user_id:
            q = q.eq("user_id", user_id)
        if status:
            q = q.eq("status", status.value)
        resp = q.order("created_at", desc=True).execute()
        return [NotificationOutboxItem.model_validate(r) for r in (resp.data or [])]

    def update_outbox_item(self, item: NotificationOutboxItem) -> NotificationOutboxItem:
        copy = item.model_copy(deep=True)
        copy.updated_at = utc_now()
        payload = copy.to_db_row()
        item_id = payload.pop("id")
        resp = self._client.table(OUTBOX_TABLE).update(payload).eq("id", item_id).execute()
        return NotificationOutboxItem.model_validate(resp.data[0]) if resp.data else copy


class TelegramDeliveryClient:
    """Server-side Telegram Bot API wrapper with safe mock mode when token is unset."""

    def __init__(self, bot_token: str | None = None, post_fn: Any | None = None) -> None:
        self.bot_token = (
            bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")
        ).strip()
        self._post = post_fn or requests.post

    def send_message(
        self,
        chat_id: str,
        text: str,
        *,
        target_type: str = "cluster",
        target_id: str = "",
        dashboard_url: str | None = None,
    ) -> tuple[bool, str | None, int | None, str | None]:
        """Send one Telegram message with inline Save/Dismiss/Open/Pause buttons.

        Returns:
            (success, provider_message_id, retry_after_seconds, error_message)
        """
        if not self.bot_token:
            logger.info("[MOCK TELEGRAM] chat_id=%s target=%s:%s", chat_id, target_type, target_id)
            return True, f"mock-{uuid4().hex[:8]}", None, None

        buttons = [
            [
                {"text": "Save", "callback_data": f"save:{target_type}:{target_id}"},
                {"text": "Dismiss", "callback_data": f"dismiss:{target_type}:{target_id}"},
            ],
            [{"text": "Pause alerts", "callback_data": "pause:alerts:all"}],
        ]
        if dashboard_url:
            buttons[1].insert(0, {"text": "Open evidence", "url": dashboard_url})

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        try:
            resp = self._post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": text,
                    "reply_markup": {"inline_keyboard": buttons},
                    "disable_web_page_preview": True,
                },
                timeout=15.0,
            )
        except Exception as exc:
            return False, None, 30, sanitize_error_message(f"network:{type(exc).__name__}")

        if resp.status_code == 429:
            retry_after = 30
            try:
                retry_after = int(resp.json().get("parameters", {}).get("retry_after", 30))
            except Exception:
                pass
            return False, None, max(1, retry_after), f"telegram_429_retry_after_{retry_after}s"

        if resp.status_code >= 500:
            return False, None, 60, f"telegram_http_{resp.status_code}"

        if resp.status_code >= 400:
            return False, None, None, f"telegram_terminal_http_{resp.status_code}"

        try:
            msg_id = str(resp.json()["result"]["message_id"])
        except Exception:
            msg_id = None
        return True, msg_id, None, None


def dispatch_pending_outbox(
    store: NotificationStore,
    client: TelegramDeliveryClient,
    *,
    user_id: str | None = None,
    max_attempts: int = 3,
    now: datetime | None = None,
) -> dict[str, int]:
    """Deliver pending or retry-due outbox items respecting quiet hours & pause."""
    ref = now or utc_now()
    stats = {"sent": 0, "skipped_quiet_hours": 0, "skipped_paused": 0, "retryable": 0, "terminal": 0}

    candidates = store.list_outbox(user_id=user_id, status=OutboxStatus.PENDING) + store.list_outbox(
        user_id=user_id, status=OutboxStatus.FAILED_RETRYABLE
    )

    for item in candidates:
        if item.next_retry_at is not None and item.next_retry_at > ref:
            continue

        prefs = store.get_preferences(item.user_id)
        if not prefs or not prefs.enabled or prefs.paused or not prefs.telegram_chat_id:
            item.status = OutboxStatus.SKIPPED_PAUSED
            store.update_outbox_item(item)
            stats["skipped_paused"] += 1
            continue

        if is_in_quiet_hours(prefs, ref):
            item.status = OutboxStatus.SKIPPED_QUIET_HOURS
            store.update_outbox_item(item)
            stats["skipped_quiet_hours"] += 1
            continue

        item.attempt_count += 1
        ok, msg_id, retry_after, err = client.send_message(
            prefs.telegram_chat_id,
            item.summary_text,
            target_type=item.target_type,
            target_id=item.target_id,
            dashboard_url=item.dashboard_url,
        )
        if ok:
            item.status = OutboxStatus.SENT
            item.provider_message_id = msg_id
            item.delivered_at = ref
            item.next_retry_at = None
            item.last_error = None
            store.update_outbox_item(item)
            stats["sent"] += 1
        elif retry_after is not None and item.attempt_count < max_attempts:
            item.status = OutboxStatus.FAILED_RETRYABLE
            item.next_retry_at = ref + timedelta(seconds=retry_after)
            item.last_error = sanitize_error_message(err)
            store.update_outbox_item(item)
            stats["retryable"] += 1
        else:
            item.status = OutboxStatus.FAILED_TERMINAL
            item.next_retry_at = None
            item.last_error = sanitize_error_message(err)
            store.update_outbox_item(item)
            stats["terminal"] += 1

    return stats


def handle_telegram_callback(
    notif_store: NotificationStore,
    validation_store: ValidationStore,
    *,
    chat_id: str,
    user_id: str | None = None,
    command_or_data: str,
    update_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Process `/start <code>`, `/stop`, and inline button callbacks idempotently."""
    ref = now or utc_now()
    text = (command_or_data or "").strip()

    # 1. `/start <ONE_TIME_CODE>` links chat_id safely via hashed expiring code
    if text.startswith("/start "):
        code = text.split(" ", 1)[1].strip()
        if not user_id:
            return {"ok": False, "error": "user_id is required to redeem link code."}
        prefs = notif_store.get_preferences(user_id)
        if not prefs or not prefs.link_code_hash or not prefs.link_code_expires_at:
            return {"ok": False, "error": "No active link code found."}
        if ref > prefs.link_code_expires_at:
            return {"ok": False, "error": "Link code has expired."}
        if not hmac.compare_digest(hash_link_code(code), prefs.link_code_hash):
            return {"ok": False, "error": "Invalid link code."}

        prefs.telegram_chat_id = str(chat_id)
        prefs.enabled = True
        prefs.paused = False
        prefs.linked_at = ref
        prefs.link_code_hash = None
        prefs.link_code_expires_at = None
        notif_store.upsert_preferences(prefs)
        return {"ok": True, "action": "linked", "user_id": user_id}

    # All other actions require an already-linked chat_id
    prefs = notif_store.find_by_chat_id(str(chat_id))
    if not prefs:
        return {"ok": False, "error": "Chat is not linked to any SignalRadar account."}

    if text == "/stop":
        prefs.enabled = False
        prefs.telegram_chat_id = None
        prefs.paused = False
        notif_store.upsert_preferences(prefs)
        return {"ok": True, "action": "unlinked", "user_id": prefs.user_id}

    if text.startswith("pause:"):
        prefs.paused = True
        notif_store.upsert_preferences(prefs)
        return {"ok": True, "action": "paused", "user_id": prefs.user_id}

    if text.startswith(("save:", "dismiss:")):
        parts = text.split(":", 2)
        if len(parts) != 3:
            return {"ok": False, "error": "Malformed callback payload."}
        action_raw, target_type_raw, target_id = parts
        idem = f"tg:{prefs.user_id}:{update_id}" if update_id else None
        fb = FeedbackRecord(
            workspace_id=prefs.workspace_id,
            user_id=prefs.user_id,
            target_type=UserFeedbackTarget(target_type_raw),
            target_id=target_id,
            action=FeedbackAction(action_raw),
            idempotency_key=idem,
            created_at=ref,
        )
        _, created = validation_store.record_feedback(fb)
        return {
            "ok": True,
            "action": action_raw,
            "target_id": target_id,
            "duplicate_callback": not created,
        }

    return {"ok": False, "error": "Unsupported callback command."}
