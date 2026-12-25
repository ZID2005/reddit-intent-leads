"""SignalRadar 2.0 opt-in Telegram notification package (Phase 4)."""

from backend.notifications.telegram_service import (
    InMemoryNotificationStore,
    NotificationFrequency,
    NotificationOutboxItem,
    NotificationPreferences,
    NotificationStore,
    OutboxStatus,
    SupabaseNotificationStore,
    TelegramDeliveryClient,
    dispatch_pending_outbox,
    generate_link_code,
    handle_telegram_callback,
    hash_link_code,
    is_in_quiet_hours,
    matches_preferences,
)

__all__ = [
    "InMemoryNotificationStore",
    "NotificationFrequency",
    "NotificationOutboxItem",
    "NotificationPreferences",
    "NotificationStore",
    "OutboxStatus",
    "SupabaseNotificationStore",
    "TelegramDeliveryClient",
    "dispatch_pending_outbox",
    "generate_link_code",
    "handle_telegram_callback",
    "hash_link_code",
    "is_in_quiet_hours",
    "matches_preferences",
]
