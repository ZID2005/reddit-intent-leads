"""
otp_service.py
--------------
Handles secure 6-digit numeric OTP generation, SHA-256 hashing,
verification attempts, and expiry/cleanup operations.
"""

import secrets
import hashlib
import logging
from datetime import datetime, timezone
from backend.scheduler import get_supabase

logger = logging.getLogger(__name__)


def generate_otp() -> str:
    """Generate a secure random 6-digit numeric OTP."""
    return "".join(secrets.choice("0123456789") for _ in range(6))


def hash_otp(otp: str) -> str:
    """Return SHA-256 hash of plaintext OTP."""
    return hashlib.sha256(otp.encode("utf-8")).hexdigest()


def get_otp_record(email: str) -> dict | None:
    """Fetch OTP record from Supabase table."""
    try:
        response = (
            get_supabase()
            .table("email_verifications")
            .select("*")
            .eq("email", email.lower().strip())
            .execute()
        )
        if response.data and len(response.data) > 0:
            return response.data[0]
    except Exception as e:
        logger.error("Failed to fetch OTP record for %s: %s", email, e)
    return None


def save_otp_record(email: str, hashed_otp: str, expires_at: datetime, resend_count: int = 1) -> bool:
    """Create or update OTP verification record."""
    email_clean = email.lower().strip()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        get_supabase().table("email_verifications").upsert({
            "email": email_clean,
            "otp_hash": hashed_otp,
            "expires_at": expires_at.isoformat(),
            "attempts": 0,
            "resend_count": resend_count,
            "verified": False,
            "updated_at": now_iso
        }).execute()
        return True
    except Exception as e:
        logger.error("Failed to save OTP record for %s: %s", email, e)
        return False


def increment_attempts(email: str) -> int:
    """Increment failed verification attempt count."""
    email_clean = email.lower().strip()
    rec = get_otp_record(email_clean)
    if not rec:
        return 0
    new_attempts = rec["attempts"] + 1
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        get_supabase().table("email_verifications").update({
            "attempts": new_attempts,
            "updated_at": now_iso
        }).eq("email", email_clean).execute()
        return new_attempts
    except Exception as e:
        logger.error("Failed to increment attempts for %s: %s", email, e)
        return rec["attempts"]


def update_resend_state(email: str, hashed_otp: str, expires_at: datetime, new_count: int) -> bool:
    """Update record with a new OTP and incremented resend count."""
    email_clean = email.lower().strip()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        get_supabase().table("email_verifications").update({
            "otp_hash": hashed_otp,
            "expires_at": expires_at.isoformat(),
            "attempts": 0,
            "resend_count": new_count,
            "updated_at": now_iso
        }).eq("email", email_clean).execute()
        return True
    except Exception as e:
        logger.error("Failed to update resend state for %s: %s", email, e)
        return False


def mark_verified(email: str) -> bool:
    """Mark verification record as verified."""
    email_clean = email.lower().strip()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        get_supabase().table("email_verifications").update({
            "verified": True,
            "updated_at": now_iso
        }).eq("email", email_clean).execute()
        return True
    except Exception as e:
        logger.error("Failed to mark %s verified: %s", email, e)
        return False


def delete_expired_otps() -> None:
    """Delete expired OTP records from database."""
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        # Delete expired OTPs that are not verified
        get_supabase().table("email_verifications").delete().lt("expires_at", now_iso).execute()
    except Exception as e:
        logger.error("Failed to delete expired OTPs: %s", e)
