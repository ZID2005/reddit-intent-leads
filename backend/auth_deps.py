"""Centralized authentication, webhook verification, and workspace-isolation helpers.

Replaces raw untrusted `X-User-Id` headers with verified Supabase Bearer JWTs
and adds fail-closed workspace membership enforcement.
"""

from __future__ import annotations

import hmac
import logging
import os
from typing import Any, Callable

from fastapi import HTTPException, Request

logger = logging.getLogger(__name__)

# Injectable hooks so unit tests run 100% offline with zero network calls.
_token_verifier_override: Callable[[str], str | None] | None = None
_membership_checker_override: Callable[[str, str], bool] | None = None


def _extract_bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("authorization") or request.headers.get("Authorization") or ""
    if not auth_header:
        return None
    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _verify_supabase_jwt(token: str) -> str | None:
    if _token_verifier_override is not None:
        return _token_verifier_override(token)
    try:
        from backend.scheduler import get_supabase

        resp = get_supabase().auth.get_user(token)
        user = getattr(resp, "user", None)
        if user is None and isinstance(resp, dict):
            user = resp.get("user")
        if user is None:
            return None
        user_id = user.get("id") if isinstance(user, dict) else getattr(user, "id", None)
        return str(user_id) if user_id else None
    except Exception as exc:
        logger.warning("JWT verification failed: %s", type(exc).__name__)
        return None


def get_verified_user_id(request: Request) -> str:
    """FastAPI dependency: require a valid Supabase Bearer JWT and return user_id.

    Never trusts raw `X-User-Id` headers.
    """
    token = _extract_bearer_token(request)
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Missing or malformed 'Authorization: Bearer <token>' header.",
        )
    user_id = _verify_supabase_jwt(token)
    if not user_id:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired authentication token.",
        )
    return user_id


def require_admin_or_verified_user(request: Request) -> str:
    """Allow either configured `X-Admin-Key` or a verified Supabase Bearer JWT."""
    admin_key = os.getenv("SCHEDULER_ADMIN_KEY", "").strip()
    provided_admin = (request.headers.get("x-admin-key") or "").strip()
    if admin_key and provided_admin and hmac.compare_digest(provided_admin, admin_key):
        return "admin_key"
    return get_verified_user_id(request)


def verify_telegram_webhook_secret(request: Request) -> None:
    """If TELEGRAM_WEBHOOK_SECRET is configured, require matching Telegram header."""
    expected = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if not expected:
        return
    provided = (request.headers.get("x-telegram-bot-api-secret-token") or "").strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Invalid Telegram webhook secret.")


def is_workspace_member(user_id: str, workspace_id: str) -> bool:
    """Return True if *user_id* is a member of *workspace_id* (fails closed)."""
    if user_id == "admin_key":
        return True
    if _membership_checker_override is not None:
        return _membership_checker_override(user_id, workspace_id)
    try:
        from backend.scheduler import get_supabase

        resp = (
            get_supabase()
            .table("memberships")
            .select("user_id")
            .eq("workspace_id", workspace_id)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        return bool(resp.data)
    except Exception as exc:
        logger.error("Workspace membership check failed: %s", exc)
        return False


def enforce_workspace_access(user_id: str, workspace_id: str) -> None:
    """Raise 403 unless *user_id* belongs to *workspace_id*."""
    if not is_workspace_member(user_id, workspace_id):
        raise HTTPException(
            status_code=403,
            detail="Access denied: you are not a member of this workspace.",
        )


def assert_same_user(authenticated_user_id: str, requested_user_id: str) -> None:
    """Prevent cross-user reads or mutations on user-scoped routes."""
    if authenticated_user_id == "admin_key":
        return
    if authenticated_user_id != requested_user_id:
        raise HTTPException(
            status_code=403,
            detail="Access denied: cannot act on another user's data.",
        )
