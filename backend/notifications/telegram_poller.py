"""Background long-polling worker for instant local Telegram bot interactivity.

Automatically stays disabled when:
  * `TELEGRAM_BOT_TOKEN` is unset,
  * `TELEGRAM_POLLING_ENABLED=false`, or
  * A public webhook URL is already configured in Telegram (`getWebhookInfo`).

Never logs bot tokens or raw private chat identifiers.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any

from backend.config import TELEGRAM_POLLING_ENABLED
from backend.intelligence.cluster_store import SupabaseClusterStore
from backend.notifications.telegram_service import (
    BOT_COMMANDS,
    NotificationStore,
    SupabaseNotificationStore,
    TelegramDeliveryClient,
    build_alert_keyboard,
    handle_telegram_callback,
)
from backend.sources.schema import sanitize_error_message
from backend.validation.store import SupabaseValidationStore, ValidationStore

logger = logging.getLogger(__name__)


def _pause_toggle_markup(paused: bool) -> dict[str, Any]:
    btn = (
        {"text": "▶ Resume alerts", "callback_data": "resume:alerts:all"}
        if paused
        else {"text": "⏸ Pause alerts", "callback_data": "pause:alerts:all"}
    )
    return {
        "inline_keyboard": [
            [btn, {"text": "📊 Status", "callback_data": "status:alerts:info"}],
        ]
    }


def _extract_alert_target(message: dict[str, Any] | None) -> tuple[str, str]:
    """Read target_type & target_id from existing inline keyboard if present."""
    if not message:
        return "cluster", ""
    rows = (message.get("reply_markup") or {}).get("inline_keyboard") or []
    for row in rows:
        for btn in row:
            data = str(btn.get("callback_data") or "")
            if data.startswith(("save:", "dismiss:")):
                parts = data.split(":", 2)
                if len(parts) == 3:
                    return parts[1], parts[2]
    return "cluster", ""


def process_telegram_update(
    update: dict[str, Any],
    *,
    notif_store: NotificationStore,
    validation_store: ValidationStore,
    client: TelegramDeliveryClient,
    cluster_store: Any | None = None,
) -> dict[str, Any]:
    """Process one Telegram update (`callback_query` or `message`) with instant UI feedback."""
    update_id = update.get("update_id")
    cb = update.get("callback_query")
    if cb:
        cb_id = str(cb.get("id") or "")
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "")
        msg_id = msg.get("message_id")
        data = str(cb.get("data") or "")
        res = handle_telegram_callback(
            notif_store,
            validation_store,
            chat_id=chat_id,
            command_or_data=data,
            update_id=str(update_id) if update_id is not None else None,
            cluster_store=cluster_store,
        )
        toast = res.get("toast") or (res.get("error") if not res.get("ok") else "Done!")
        client.answer_callback_query(cb_id, toast, show_alert=False)

        if res.get("ok") and chat_id and msg_id is not None:
            action = res.get("action")
            if action in ("save", "dismiss"):
                new_markup = build_alert_keyboard(
                    target_type=res.get("target_type", "cluster"),
                    target_id=res.get("target_id", ""),
                    saved=(action == "save"),
                    dismissed=(action == "dismiss"),
                    paused=bool(res.get("paused")),
                )
                client.edit_message_reply_markup(chat_id, msg_id, new_markup)
            elif action in ("paused", "resumed"):
                target_type, target_id = _extract_alert_target(msg)
                if target_id:
                    new_markup = build_alert_keyboard(
                        target_type=target_type,
                        target_id=target_id,
                        paused=(action == "paused"),
                    )
                else:
                    new_markup = _pause_toggle_markup(paused=(action == "paused"))
                client.edit_message_reply_markup(chat_id, msg_id, new_markup)
            elif action == "status" and res.get("reply_html"):
                client.send_plain_message(
                    chat_id,
                    res["reply_html"],
                    reply_markup=_pause_toggle_markup(paused=bool(res.get("paused"))),
                )
        return res

    msg = update.get("message") or {}
    text = str(msg.get("text") or "").strip()
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    if not chat_id or not text:
        return {"ok": False, "ignored": True}

    res = handle_telegram_callback(
        notif_store,
        validation_store,
        chat_id=chat_id,
        command_or_data=text,
        update_id=str(update_id) if update_id is not None else None,
        cluster_store=cluster_store,
    )
    reply_html = res.get("reply_html")
    if reply_html:
        markup = None
        if res.get("action") in ("status", "paused", "resumed", "welcome"):
            markup = _pause_toggle_markup(paused=bool(res.get("paused")))
        client.send_plain_message(chat_id, reply_html, reply_markup=markup)
    elif not res.get("ok") and text.startswith("/"):
        client.send_plain_message(chat_id, f"⚠️ {res.get('error', 'Could not process command.')}")
    return res


class TelegramPoller:
    """Daemon thread polling Telegram `getUpdates` when webhook mode isn't configured."""

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.running = False
        self.mode = "disabled"  # disabled | polling | webhook
        self.bot_username: str | None = None
        self.last_poll_at: str | None = None
        self.updates_processed = 0
        self.last_error: str | None = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "mode": self.mode,
                "bot_username": self.bot_username,
                "last_poll_at": self.last_poll_at,
                "updates_processed": self.updates_processed,
                "last_error": self.last_error,
            }

    def start(self) -> None:
        if not TELEGRAM_POLLING_ENABLED:
            logger.info("Telegram polling disabled via TELEGRAM_POLLING_ENABLED.")
            return
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            logger.info("Telegram polling skipped: TELEGRAM_BOT_TOKEN not set.")
            return

        client = TelegramDeliveryClient(bot_token=token)
        wh = client.get_webhook_info()
        if wh.get("url"):
            with self._lock:
                self.mode = "webhook"
            logger.info("Telegram webhook URL is active — long-polling skipped.")
            return

        me = client.get_me()
        bot_username = me.get("username")
        client.set_my_commands(BOT_COMMANDS)

        with self._lock:
            self.running = True
            self.mode = "polling"
            self.bot_username = bot_username
            self.last_error = None

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(token,),
            daemon=True,
            name="telegram-poller",
        )
        self._thread.start()
        logger.info("Telegram live polling started for @%s", bot_username or "bot")

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            self.running = False

    def _run_loop(self, token: str) -> None:
        client = TelegramDeliveryClient(bot_token=token)
        notif_store = SupabaseNotificationStore()
        validation_store = SupabaseValidationStore()
        cluster_store = SupabaseClusterStore()
        offset: int | None = None

        while not self._stop_event.is_set():
            try:
                updates = client.get_updates(offset=offset, timeout=15)
                with self._lock:
                    self.last_poll_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    self.last_error = None
                for upd in updates:
                    uid = upd.get("update_id")
                    if isinstance(uid, int):
                        offset = uid + 1
                    try:
                        process_telegram_update(
                            upd,
                            notif_store=notif_store,
                            validation_store=validation_store,
                            client=client,
                            cluster_store=cluster_store,
                        )
                        with self._lock:
                            self.updates_processed += 1
                    except Exception as exc:
                        logger.warning("Failed to process Telegram update: %s", sanitize_error_message(str(exc)))
            except Exception as exc:
                with self._lock:
                    self.last_error = sanitize_error_message(f"poll:{type(exc).__name__}")
                self._stop_event.wait(3.0)


TELEGRAM_POLLER = TelegramPoller()
