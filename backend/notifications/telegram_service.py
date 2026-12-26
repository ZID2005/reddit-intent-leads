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
import html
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
    def find_by_link_code_hash(self, code_hash: str) -> NotificationPreferences | None:
        ...

    @abstractmethod
    def list_workspace_preferences(self, workspace_id: str) -> list[NotificationPreferences]:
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

    def find_by_link_code_hash(self, code_hash: str) -> NotificationPreferences | None:
        for p in self._prefs.values():
            if p.link_code_hash and hmac.compare_digest(p.link_code_hash, code_hash):
                return p.model_copy(deep=True)
        return None

    def list_workspace_preferences(self, workspace_id: str) -> list[NotificationPreferences]:
        return [
            p.model_copy(deep=True)
            for p in self._prefs.values()
            if p.workspace_id == workspace_id and p.enabled and not p.paused and p.telegram_chat_id
        ]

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

    def find_by_link_code_hash(self, code_hash: str) -> NotificationPreferences | None:
        resp = (
            self._client.table(PREFS_TABLE)
            .select("*")
            .eq("link_code_hash", code_hash)
            .limit(1)
            .execute()
        )
        return NotificationPreferences.model_validate(resp.data[0]) if resp.data else None

    def list_workspace_preferences(self, workspace_id: str) -> list[NotificationPreferences]:
        resp = (
            self._client.table(PREFS_TABLE)
            .select("*")
            .eq("workspace_id", workspace_id)
            .eq("enabled", True)
            .eq("paused", False)
            .execute()
        )
        return [
            NotificationPreferences.model_validate(row)
            for row in (resp.data or [])
            if row.get("telegram_chat_id")
        ]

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


BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "status", "description": "View alert status, filters, and sent count"},
    {"command": "digest", "description": "Show top opportunities from your workspace"},
    {"command": "pause", "description": "Pause incoming Telegram alerts"},
    {"command": "resume", "description": "Resume incoming Telegram alerts"},
    {"command": "help", "description": "Show available bot commands"},
    {"command": "stop", "description": "Unlink this chat from SignalRadar"},
]


def _score_bar(value: int | None, width: int = 10) -> str:
    if value is None:
        return "░" * width
    clamped = max(0, min(100, int(value)))
    filled = round((clamped / 100) * width)
    return ("█" * filled) + ("░" * (width - filled))


def format_opportunity_alert_html(
    *,
    title: str,
    project_id: str = "design-approvals",
    strength: str = "moderate",
    freshness: str = "fresh",
    independent_count: int = 0,
    duplicate_count: int = 0,
    counterevidence_count: int = 0,
    relevance: int | None = None,
    pain: int | None = None,
    urgency: int | None = None,
    purchase_intent: int | None = None,
    alternatives: list[str] | None = None,
    top_quote: str | None = None,
    header: str = "SignalRadar Opportunity",
) -> str:
    """Render a crisp, scannable Telegram HTML card with safe escaping."""
    strength_l = strength.lower()
    strength_dot = "🟢" if strength_l == "strong" else ("🟡" if strength_l == "moderate" else "⚪")
    fresh_dot = "🕒" if freshness.lower() == "fresh" else "🕰"
    lines = [
        f"{strength_dot} <b>{html.escape(strength.upper())}</b>  ·  {fresh_dot} {html.escape(freshness.capitalize())}  ·  <code>{html.escape(project_id)}</code>",
        "━━━━━━━━━━━━━━━━━━",
        f"<b>{html.escape(title)}</b>",
        f"<i>{html.escape(header)}</i>",
        "",
        "<b>Evidence</b>",
        (
            f"• <code>{independent_count}</code> independent  ·  "
            f"<code>{duplicate_count}</code> dup filtered  ·  "
            f"<code>{counterevidence_count}</code> counterexample"
        ),
        "",
        "<b>Scores</b>",
        f"<code>REL   </code> <code>{_score_bar(relevance)}</code>  <b>{'—' if relevance is None else relevance}</b>",
        f"<code>PAIN  </code> <code>{_score_bar(pain)}</code>  <b>{'—' if pain is None else pain}</b>",
        f"<code>URG   </code> <code>{_score_bar(urgency)}</code>  <b>{'—' if urgency is None else urgency}</b>",
        f"<code>INTENT</code> <code>{_score_bar(purchase_intent)}</code>  <b>{'—' if purchase_intent is None else purchase_intent}</b>",
    ]
    if alternatives:
        alt_pills = "  ".join(f"<code>{html.escape(a)}</code>" for a in alternatives[:6])
        lines.extend(["", "<b>Alternatives mentioned</b>", alt_pills])
    if top_quote:
        trimmed = top_quote.strip()[:220]
        lines.extend(["", f"<blockquote>“{html.escape(trimmed)}”</blockquote>"])
    lines.extend(["", "<i>Tap an action below — syncs directly with SignalRadar.</i>"])
    return "\n".join(lines)[:1500]


def build_alert_keyboard(
    *,
    target_type: str = "cluster",
    target_id: str = "",
    dashboard_url: str | None = None,
    saved: bool = False,
    dismissed: bool = False,
    paused: bool = False,
) -> dict[str, list[list[dict[str, str]]]]:
    """Build stateful two-row inline keyboard for an alert card."""
    save_label = "✅ Saved" if saved else "⭐ Save"
    dismiss_label = "🚫 Dismissed" if dismissed else "✕ Dismiss"
    row1 = [
        {"text": save_label, "callback_data": f"save:{target_type}:{target_id}"},
        {"text": dismiss_label, "callback_data": f"dismiss:{target_type}:{target_id}"},
    ]
    row2: list[dict[str, str]] = []
    if dashboard_url and dashboard_url.startswith(("https://", "http://")) and "localhost" not in dashboard_url and "127.0.0.1" not in dashboard_url:
        row2.append({"text": "🔎 Open evidence", "url": dashboard_url})
    else:
        row2.append({"text": "📊 Status", "callback_data": "status:alerts:info"})
    if paused:
        row2.append({"text": "▶ Resume alerts", "callback_data": "resume:alerts:all"})
    else:
        row2.append({"text": "⏸ Pause", "callback_data": "pause:alerts:all"})
    return {"inline_keyboard": [row1, row2]}


class TelegramDeliveryClient:
    """Server-side Telegram Bot API wrapper with safe mock mode when token is unset."""

    def __init__(self, bot_token: str | None = None, post_fn: Any | None = None, get_fn: Any | None = None) -> None:
        self.bot_token = (
            bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")
        ).strip()
        self._post = post_fn or requests.post
        self._get = get_fn or requests.get

    def _api_url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.bot_token}/{method}"

    def send_message(
        self,
        chat_id: str,
        text: str,
        *,
        target_type: str = "cluster",
        target_id: str = "",
        dashboard_url: str | None = None,
        parse_mode: str = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> tuple[bool, str | None, int | None, str | None]:
        """Send one Telegram alert card with inline Save/Dismiss/Status/Pause buttons."""
        if not self.bot_token:
            logger.info("[MOCK TELEGRAM] chat_id=%s target=%s:%s", chat_id, target_type, target_id)
            return True, f"mock-{uuid4().hex[:8]}", None, None

        markup = reply_markup or build_alert_keyboard(
            target_type=target_type,
            target_id=target_id,
            dashboard_url=dashboard_url,
        )
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "reply_markup": markup,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode

        try:
            resp = self._post(self._api_url("sendMessage"), json=payload, timeout=15.0)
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

    def send_plain_message(
        self,
        chat_id: str,
        text: str,
        *,
        parse_mode: str = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        """Send a command reply or confirmation card."""
        if not self.bot_token:
            return True
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            resp = self._post(self._api_url("sendMessage"), json=payload, timeout=12.0)
            return resp.status_code == 200
        except Exception:
            return False

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str,
        *,
        show_alert: bool = False,
    ) -> bool:
        """Acknowledge an inline button tap immediately so Telegram stops spinning."""
        if not self.bot_token or not callback_query_id:
            return True
        try:
            resp = self._post(
                self._api_url("answerCallbackQuery"),
                json={
                    "callback_query_id": callback_query_id,
                    "text": text[:190],
                    "show_alert": show_alert,
                },
                timeout=8.0,
            )
            return resp.status_code == 200
        except Exception:
            return False

    def edit_message_reply_markup(
        self,
        chat_id: str,
        message_id: int | str,
        reply_markup: dict[str, Any],
    ) -> bool:
        """Update inline button labels in place (e.g. Save -> Saved)."""
        if not self.bot_token or not message_id:
            return True
        try:
            resp = self._post(
                self._api_url("editMessageReplyMarkup"),
                json={
                    "chat_id": chat_id,
                    "message_id": int(message_id),
                    "reply_markup": reply_markup,
                },
                timeout=8.0,
            )
            return resp.status_code == 200
        except Exception:
            return False

    def get_webhook_info(self) -> dict[str, Any]:
        if not self.bot_token:
            return {}
        try:
            resp = self._get(self._api_url("getWebhookInfo"), timeout=10.0)
            if resp.status_code == 200 and resp.json().get("ok"):
                return resp.json().get("result") or {}
        except Exception:
            pass
        return {}

    def get_me(self) -> dict[str, Any]:
        if not self.bot_token:
            return {}
        try:
            resp = self._get(self._api_url("getMe"), timeout=10.0)
            if resp.status_code == 200 and resp.json().get("ok"):
                return resp.json().get("result") or {}
        except Exception:
            pass
        return {}

    def get_updates(self, *, offset: int | None = None, timeout: int = 20) -> list[dict[str, Any]]:
        if not self.bot_token:
            return []
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": '["message","callback_query"]'}
        if offset is not None:
            params["offset"] = offset
        resp = self._get(self._api_url("getUpdates"), params=params, timeout=timeout + 10)
        if resp.status_code == 200 and resp.json().get("ok"):
            return resp.json().get("result") or []
        return []

    def set_my_commands(self, commands: list[dict[str, str]] | None = None) -> bool:
        if not self.bot_token:
            return True
        try:
            resp = self._post(
                self._api_url("setMyCommands"),
                json={"commands": commands or BOT_COMMANDS},
                timeout=10.0,
            )
            return resp.status_code == 200
        except Exception:
            return False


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


def auto_enqueue_and_dispatch_cluster_alerts(
    clusters: list[Any],
    *,
    workspace_id: str,
    notif_store: NotificationStore,
    telegram_client: TelegramDeliveryClient,
    now: datetime | None = None,
) -> dict[str, int]:
    """Queue & deliver matching rebuilt opportunity clusters to linked workspace users.

    Dedupe key uses `(cluster.id, evidence_strength)` so users receive one alert per
    opportunity (and at most one follow-up if evidence upgrades e.g. weak -> strong).
    """
    summary = {"enqueued": 0, "sent": 0, "skipped_quiet_hours": 0, "skipped_paused": 0}
    if not clusters:
        return summary

    subscribers = notif_store.list_workspace_preferences(workspace_id)
    if not subscribers:
        return summary

    for prefs in subscribers:
        user_queued = False
        for c in clusters:
            strength = str(
                c.evidence_strength.value if hasattr(c.evidence_strength, "value") else c.evidence_strength
            )
            freshness = str(
                c.freshness_status.value if hasattr(c.freshness_status, "value") else c.freshness_status
            )
            category = "buying_intent" if (c.avg_purchase_intent or 0) >= 60 else "pain_point"
            if not matches_preferences(
                prefs,
                category=category,
                relevance=c.avg_relevance,
                purchase_intent=c.avg_purchase_intent,
            ):
                continue

            card_html = format_opportunity_alert_html(
                title=c.issue_statement,
                project_id=c.project_id,
                strength=strength,
                freshness=freshness,
                independent_count=int(getattr(c, "independent_count", 0) or 0),
                duplicate_count=int(getattr(c, "duplicate_count", 0) or 0),
                counterevidence_count=int(getattr(c, "counterevidence_count", 0) or 0),
                relevance=c.avg_relevance,
                pain=c.avg_pain_severity,
                urgency=c.avg_urgency,
                purchase_intent=c.avg_purchase_intent,
                alternatives=list(getattr(c, "mentioned_alternatives", None) or []),
                header="Auto-detected SignalRadar Opportunity",
            )
            item = NotificationOutboxItem(
                workspace_id=workspace_id,
                user_id=prefs.user_id,
                signal_key=f"cluster:{c.id}:{strength}",
                target_type="cluster",
                target_id=c.id,
                summary_text=card_html,
                status=OutboxStatus.PENDING,
            )
            _, created = notif_store.enqueue_outbox(item)
            if created:
                summary["enqueued"] += 1
                user_queued = True

        if user_queued:
            stats = dispatch_pending_outbox(notif_store, telegram_client, user_id=prefs.user_id, now=now)
            summary["sent"] += stats.get("sent", 0)
            summary["skipped_quiet_hours"] += stats.get("skipped_quiet_hours", 0)
            summary["skipped_paused"] += stats.get("skipped_paused", 0)

    return summary


def _format_status_html(prefs: NotificationPreferences, notif_store: NotificationStore) -> str:
    state_badge = "⏸ <b>Paused</b>" if prefs.paused else ("🟢 <b>Active</b>" if prefs.enabled else "⚪ <b>Disabled</b>")
    sent_count = len(notif_store.list_outbox(user_id=prefs.user_id, status=OutboxStatus.SENT))
    cats = ", ".join(prefs.opt_in_categories) if prefs.opt_in_categories else "all"
    quiet = (
        f"{prefs.quiet_hours_start:02d}:00–{prefs.quiet_hours_end:02d}:00 ({prefs.timezone})"
        if prefs.quiet_hours_start is not None and prefs.quiet_hours_end is not None
        else "off"
    )
    return "\n".join([
        "<b>SignalRadar Alert Status</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"State: {state_badge}",
        f"Workspace: <code>{html.escape(prefs.workspace_id)}</code>",
        f"Frequency: <code>{html.escape(prefs.frequency.value)}</code>",
        f"Filters: <code>rel ≥ {prefs.min_relevance}</code>  ·  <code>intent ≥ {prefs.min_purchase_intent}</code>",
        f"Categories: <code>{html.escape(cats)}</code>",
        f"Quiet hours: <code>{html.escape(quiet)}</code>",
        f"Alerts delivered: <code>{sent_count}</code>",
    ])


def _format_help_html() -> str:
    return "\n".join([
        "<b>SignalRadar Bot Commands</b>",
        "━━━━━━━━━━━━━━━━━━",
        "• /status — Live alert settings & sent count",
        "• /digest — Top opportunities snapshot",
        "• /pause — Pause incoming alerts",
        "• /resume — Resume incoming alerts",
        "• /stop — Unlink this chat from SignalRadar",
        "• /help — Show this menu",
    ])


def _format_digest_html(workspace_id: str, cluster_store: Any | None) -> str:
    if cluster_store is None:
        return "<i>Digest unavailable right now — try opening SignalRadar Intelligence.</i>"
    try:
        clusters = cluster_store.list_clusters(workspace_id=workspace_id, project_id=None)
    except Exception:
        return "<i>Could not fetch opportunities right now.</i>"
    if not clusters:
        return f"No opportunity clusters found in <code>{html.escape(workspace_id)}</code> yet."
    ranked = sorted(
        clusters,
        key=lambda c: (
            {"strong": 3, "moderate": 2, "weak": 1}.get(str(getattr(c, "evidence_strength", "")).lower(), 0),
            int(getattr(c, "avg_relevance", 0) or 0),
            int(getattr(c, "avg_pain_severity", 0) or 0),
        ),
        reverse=True,
    )[:5]
    lines = [
        f"<b>Top Opportunities</b>  ·  <code>{html.escape(workspace_id)}</code>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    for idx, c in enumerate(ranked, 1):
        strength = str(getattr(c, "evidence_strength", "weak")).lower()
        dot = "🟢" if strength == "strong" else ("🟡" if strength == "moderate" else "⚪")
        fresh = str(getattr(c, "freshness_status", "stale")).lower()
        rel = getattr(c, "avg_relevance", None)
        pain = getattr(c, "avg_pain_severity", None)
        saved_mark = " ★" if getattr(c, "is_saved", False) else ""
        lines.append(
            f"{idx}. {dot} <b>{html.escape(str(c.issue_statement))}</b>{saved_mark}\n"
            f"   <code>{html.escape(str(c.project_id))}</code> · {fresh} · "
            f"REL <code>{'—' if rel is None else rel}</code> · PAIN <code>{'—' if pain is None else pain}</code>"
        )
    return "\n".join(lines)


def handle_telegram_callback(
    notif_store: NotificationStore,
    validation_store: ValidationStore,
    *,
    chat_id: str,
    user_id: str | None = None,
    command_or_data: str,
    update_id: str | None = None,
    cluster_store: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Process bot commands & inline button callbacks idempotently."""
    ref = now or utc_now()
    text = (command_or_data or "").strip()

    # 1. `/start <ONE_TIME_CODE>` links chat_id safely via hashed expiring code
    if text.startswith("/start "):
        code = text.split(" ", 1)[1].strip()
        code_hash = hash_link_code(code)
        prefs = notif_store.get_preferences(user_id) if user_id else notif_store.find_by_link_code_hash(code_hash)
        if not prefs or not prefs.link_code_hash or not prefs.link_code_expires_at:
            return {"ok": False, "error": "No active link code found. Generate a fresh code in SignalRadar."}
        if ref > prefs.link_code_expires_at:
            return {"ok": False, "error": "Link code has expired. Generate a fresh code in SignalRadar."}
        if not hmac.compare_digest(code_hash, prefs.link_code_hash):
            return {"ok": False, "error": "Invalid link code."}

        prefs.telegram_chat_id = str(chat_id)
        prefs.enabled = True
        prefs.paused = False
        prefs.linked_at = ref
        prefs.link_code_hash = None
        prefs.link_code_expires_at = None
        notif_store.upsert_preferences(prefs)
        return {
            "ok": True,
            "action": "linked",
            "user_id": prefs.user_id,
            "reply_html": (
                "<b>Connected to SignalRadar 2.0</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"Workspace: <code>{html.escape(prefs.workspace_id)}</code>\n"
                "Status: 🟢 <b>Active</b>\n\n"
                "You'll get crisp opportunity alerts with instant <b>Save</b>, <b>Dismiss</b>, and <b>Pause</b> buttons.\n\n"
                + _format_help_html()
            ),
        }

    # All other actions require an already-linked chat_id
    prefs = notif_store.find_by_chat_id(str(chat_id))
    if not prefs:
        if text in ("/start", "/help"):
            return {
                "ok": False,
                "action": "unlinked_prompt",
                "error": "Chat is not linked yet.",
                "reply_html": (
                    "<b>Welcome to SignalRadar 2.0</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    "To link this chat:\n"
                    "1. Open <b>/intelligence → Telegram Alerts</b>\n"
                    "2. Click <b>Generate Link Code</b>\n"
                    "3. Send <code>/start CODE</code> right here."
                ),
            }
        return {"ok": False, "error": "Chat is not linked to any SignalRadar account."}

    if text == "/start":
        return {
            "ok": True,
            "action": "welcome",
            "user_id": prefs.user_id,
            "paused": prefs.paused,
            "reply_html": _format_status_html(prefs, notif_store) + "\n\n" + _format_help_html(),
        }

    if text == "/help":
        return {
            "ok": True,
            "action": "help",
            "user_id": prefs.user_id,
            "paused": prefs.paused,
            "reply_html": _format_help_html(),
        }

    if text == "/status" or text.startswith("status:"):
        return {
            "ok": True,
            "action": "status",
            "user_id": prefs.user_id,
            "paused": prefs.paused,
            "reply_html": _format_status_html(prefs, notif_store),
            "toast": "Status sent below",
        }

    if text == "/digest":
        return {
            "ok": True,
            "action": "digest",
            "user_id": prefs.user_id,
            "paused": prefs.paused,
            "reply_html": _format_digest_html(prefs.workspace_id, cluster_store),
        }

    if text == "/stop":
        prefs.enabled = False
        prefs.telegram_chat_id = None
        prefs.paused = False
        notif_store.upsert_preferences(prefs)
        return {
            "ok": True,
            "action": "unlinked",
            "user_id": prefs.user_id,
            "reply_html": "🔌 <b>Unlinked from SignalRadar.</b>\nYou won't receive any more alerts. You can re-link anytime in <b>/intelligence → Telegram Alerts</b>.",
        }

    if text == "/pause" or text.startswith("pause:"):
        prefs.paused = True
        notif_store.upsert_preferences(prefs)
        return {
            "ok": True,
            "action": "paused",
            "user_id": prefs.user_id,
            "paused": True,
            "toast": "Alerts paused — send /resume anytime",
            "reply_html": "⏸ <b>Alerts paused.</b>\nTap <b>Resume alerts</b> or send <code>/resume</code> when you're ready.",
        }

    if text == "/resume" or text.startswith("resume:"):
        prefs.paused = False
        prefs.enabled = True
        notif_store.upsert_preferences(prefs)
        return {
            "ok": True,
            "action": "resumed",
            "user_id": prefs.user_id,
            "paused": False,
            "toast": "Alerts resumed!",
            "reply_html": "▶️ <b>Alerts resumed.</b>\nMatching signals will arrive outside your quiet hours.",
        }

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
        cluster_synced = False
        if cluster_store is not None and target_type_raw == "cluster":
            try:
                cluster_store.set_saved(target_id, action_raw == "save")
                cluster_synced = True
            except Exception as exc:
                logger.warning("Could not sync cluster is_saved for %s: %s", target_id, exc)
        toast = (
            "Saved to SignalRadar Opportunities!"
            if action_raw == "save"
            else "Dismissed — thanks for the feedback!"
        )
        return {
            "ok": True,
            "action": action_raw,
            "target_type": target_type_raw,
            "target_id": target_id,
            "duplicate_callback": not created,
            "cluster_synced": cluster_synced,
            "paused": prefs.paused,
            "toast": toast,
        }

    return {"ok": False, "error": "Unsupported callback command."}
