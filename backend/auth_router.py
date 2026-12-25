"""
auth_router.py
--------------
FastAPI router managing custom OTP signup, verification, resending,
password resets, and status checks.
"""

from __future__ import annotations

import logging
import hmac
import re
from datetime import datetime, timezone, timedelta
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request, Depends
from backend.auth_deps import require_admin_or_verified_user
from pydantic import BaseModel, EmailStr, Field

from backend.config import (
    OTP_EXPIRY_MINUTES,
    OTP_MAX_ATTEMPTS,
    OTP_MAX_RESENDS,
)
from backend.scheduler import limiter, get_supabase
from backend.email_service import (
    send_verification_email,
    send_password_reset_email,
    send_welcome_email,
)
from backend.otp_service import (
    generate_otp,
    hash_otp,
    get_otp_record,
    save_otp_record,
    increment_attempts,
    update_resend_state,
    mark_verified,
    delete_expired_otps,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["Auth"])


# ── Request/Response Models ────────────────────────────────────────────────

class SignupRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=6, description="Password must be at least 6 characters.")

class VerifyOTPRequest(BaseModel):
    email: EmailStr
    otp: str = Field(..., min_length=6, max_length=6)
    password: Optional[str] = None

class ResendOTPRequest(BaseModel):
    email: EmailStr

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    email: EmailStr
    otp: str = Field(..., min_length=6, max_length=6)
    new_password: str = Field(..., min_length=6)

class CheckVerificationRequest(BaseModel):
    email: EmailStr

class TestEmailRequest(BaseModel):
    email: EmailStr


# ── Helper functions ───────────────────────────────────────────────────────

def _get_supabase_user(email: str) -> Any | None:
    """Find a user in Supabase by email using admin client."""
    email_clean = email.lower().strip()
    try:
        resp = get_supabase().auth.admin.list_users()
        users = []
        if hasattr(resp, "users"):
            users = resp.users
        elif isinstance(resp, list):
            users = resp
        elif hasattr(resp, "data"):
            data = resp.data
            if isinstance(data, list):
                users = data
            elif hasattr(data, "users"):
                users = data.users
        
        for u in users:
            u_email = None
            if isinstance(u, dict):
                u_email = u.get("email")
            else:
                u_email = getattr(u, "email", None)
            
            if u_email and u_email.lower().strip() == email_clean:
                return u
    except Exception as e:
        logger.error("Failed to list users from Supabase: %s", e)
    return None


def _is_user_verified(user: Any) -> bool:
    """Check if the Supabase user is verified (email confirmed)."""
    if not user:
        return False
    if isinstance(user, dict):
        return bool(user.get("email_confirmed_at"))
    return bool(getattr(user, "email_confirmed_at", None))


def _get_user_id(user: Any) -> str | None:
    """Extract ID from Supabase user."""
    if not user:
        return None
    if isinstance(user, dict):
        return user.get("id")
    return getattr(user, "id", None)


def _verify_otp_securely(provided_otp: str, stored_hash: str) -> bool:
    """Constant-time comparison verification of OTP."""
    provided_hash = hash_otp(provided_otp)
    return hmac.compare_digest(provided_hash, stored_hash)


# ── Endpoints ──────────────────────────────────────────────────────────────

@router.post("/signup")
@limiter.limit("5/minute")
def signup(body: SignupRequest, request: Request) -> dict[str, str]:
    """
    Validates user credentials, creates a local verification code,
    and sends the OTP via Resend. Does NOT create a verified user in Supabase yet.
    """
    delete_expired_otps()
    email = body.email.lower().strip()
    
    # Check if user already exists and is verified
    sb_user = _get_supabase_user(email)
    if sb_user and _is_user_verified(sb_user):
        raise HTTPException(
            status_code=400,
            detail="Email is already registered and verified. Please log in instead."
        )

    # Check for existing OTP record to enforce rate-limiting
    rec = get_otp_record(email)
    now = datetime.now(timezone.utc)
    
    resend_count = 1
    if rec:
        updated_at = datetime.fromisoformat(rec["updated_at"].replace("Z", "+00:00"))
        # Check 15-minute rate limit for sending OTPs
        if rec["resend_count"] >= OTP_MAX_RESENDS:
            if now - updated_at < timedelta(minutes=15):
                raise HTTPException(
                    status_code=429,
                    detail="Too many verification requests. Please try again after 15 minutes."
                )
            else:
                # 15 minutes passed, reset count
                resend_count = 1
        else:
            # If within 15 minutes, increment count
            if now - updated_at < timedelta(minutes=15):
                resend_count = rec["resend_count"] + 1
            else:
                resend_count = 1

    # Generate OTP
    otp = generate_otp()
    hashed_otp = hash_otp(otp)
    expires_at = now + timedelta(minutes=OTP_EXPIRY_MINUTES)
    
    # Save/Update verification record
    saved = save_otp_record(email, hashed_otp, expires_at, resend_count)
    if not saved:
        raise HTTPException(status_code=500, detail="Database write failure.")

    # Send verification email via Resend
    sent = send_verification_email(email, otp)
    if not sent:
        raise HTTPException(status_code=500, detail="Failed to dispatch verification email.")

    return {"message": "OTP_SENT"}


@router.post("/verify-otp")
@limiter.limit("10/minute")
def verify_otp(body: VerifyOTPRequest, request: Request) -> dict[str, Any]:
    """
    Verifies user OTP. Upon success, creates or confirms the user account
    in Supabase, signs them in, and returns the session token.
    """
    delete_expired_otps()
    email = body.email.lower().strip()
    otp = body.otp.strip()
    
    rec = get_otp_record(email)
    if not rec:
        raise HTTPException(status_code=400, detail="No verification session found. Please sign up again.")

    now = datetime.now(timezone.utc)
    updated_at = datetime.fromisoformat(rec["updated_at"].replace("Z", "+00:00"))
    expires_at = datetime.fromisoformat(rec["expires_at"].replace("Z", "+00:00"))

    # 1. Check Lockout State (Rate Limit: 5 failed attempts locks for 15 minutes)
    if rec["attempts"] >= OTP_MAX_ATTEMPTS:
        if now - updated_at < timedelta(minutes=15):
            raise HTTPException(
                status_code=429,
                detail="Verification locked due to too many failed attempts. Please try again in 15 minutes."
            )
        else:
            # Reset attempts after lock duration expires
            try:
                get_supabase().table("email_verifications").update({"attempts": 0}).eq("email", email).execute()
                rec["attempts"] = 0
            except Exception:
                pass

    # 2. Check Expiry
    if now > expires_at:
        raise HTTPException(status_code=400, detail="Verification code has expired. Please request a new one.")

    # 3. Check constant-time comparison
    if not _verify_otp_securely(otp, rec["otp_hash"]):
        # Incorrect OTP -> increment attempts
        attempts = increment_attempts(email)
        remaining = OTP_MAX_ATTEMPTS - attempts
        if remaining <= 0:
            raise HTTPException(
                status_code=429,
                detail="Verification locked due to too many failed attempts. Please try again in 15 minutes."
            )
        raise HTTPException(
            status_code=400,
            detail=f"Invalid verification code. {remaining} attempt(s) remaining."
        )

    # 4. Success -> Mark verified
    mark_verified(email)

    # 5. Create or confirm user in Supabase
    sb_user = _get_supabase_user(email)
    user_id = _get_user_id(sb_user)

    try:
        if not sb_user:
            # Create user directly confirmed in Supabase (we must have password in request body)
            if not body.password:
                raise HTTPException(
                    status_code=400,
                    detail="Registration password is required for initial verification."
                )
            
            create_resp = get_supabase().auth.admin.create_user({
                "email": email,
                "password": body.password,
                "email_confirm": True
            })
            # Handle user creation response objects/dictionaries
            if not create_resp:
                raise RuntimeError("Empty response from user creation.")
        else:
            # Confirm existing unconfirmed user
            get_supabase().auth.admin.update_user_by_id(
                user_id,
                {"email_confirm": True}
            )
            # If password is provided, update it to sync
            if body.password:
                get_supabase().auth.admin.update_user_by_id(
                    user_id,
                    {"password": body.password}
                )
    except Exception as e:
        logger.error("Failed to provision user in Supabase Auth: %s", e)
        raise HTTPException(status_code=500, detail=f"Authentication synchronization failure: {e}")

    # 6. Sign user in to establish session
    # Password must be provided by frontend
    password_to_use = body.password
    if not password_to_use:
        raise HTTPException(status_code=400, detail="Password is required to generate session.")

    try:
        auth_resp = get_supabase().auth.sign_in_with_password({
            "email": email,
            "password": password_to_use
        })
        
        # Clean up database record
        get_supabase().table("email_verifications").delete().eq("email", email).execute()
        
        # Send Welcome email
        send_welcome_email(email)

        # Build response payload matches Supabase GoTrue session structure
        session_data = {}
        if hasattr(auth_resp, "session") and auth_resp.session:
            session = auth_resp.session
            session_data = {
                "access_token": session.access_token,
                "refresh_token": session.refresh_token,
                "expires_in": session.expires_in,
                "token_type": session.token_type,
                "user": auth_resp.user.dict() if hasattr(auth_resp, "user") and hasattr(auth_resp.user, "dict") else {}
            }
        elif isinstance(auth_resp, dict) and "session" in auth_resp:
            session_data = auth_resp["session"]
        else:
            # Return raw string/payload if standard attributes are missing
            session_data = {"raw": str(auth_resp)}
            
        return {"message": "VERIFIED", "session": session_data}
    except Exception as e:
        logger.error("Failed to sign in verified user: %s", e)
        raise HTTPException(status_code=401, detail="OTP verified successfully, but login session generation failed.")


@router.post("/resend-verification")
@limiter.limit("3/minute")
def resend_verification(body: ResendOTPRequest, request: Request) -> dict[str, str]:
    """Resends a new verification code, subject to 3 resends per 15-minute rate limit."""
    delete_expired_otps()
    email = body.email.lower().strip()

    rec = get_otp_record(email)
    now = datetime.now(timezone.utc)
    
    resend_count = 1
    if rec:
        updated_at = datetime.fromisoformat(rec["updated_at"].replace("Z", "+00:00"))
        if rec["resend_count"] >= OTP_MAX_RESENDS:
            if now - updated_at < timedelta(minutes=15):
                raise HTTPException(
                    status_code=429,
                    detail="Too many verification requests. Please try again after 15 minutes."
                )
            else:
                resend_count = 1
        else:
            if now - updated_at < timedelta(minutes=15):
                resend_count = rec["resend_count"] + 1
            else:
                resend_count = 1

    otp = generate_otp()
    hashed_otp = hash_otp(otp)
    expires_at = now + timedelta(minutes=OTP_EXPIRY_MINUTES)
    
    saved = save_otp_record(email, hashed_otp, expires_at, resend_count)
    if not saved:
        raise HTTPException(status_code=500, detail="Database write failure.")

    sent = send_verification_email(email, otp)
    if not sent:
        raise HTTPException(status_code=500, detail="Failed to dispatch verification email.")

    return {"message": "OTP_SENT"}


@router.post("/send-password-reset")
@limiter.limit("3/minute")
def send_password_reset(body: ForgotPasswordRequest, request: Request) -> dict[str, str]:
    """Triggers a password reset code verification via Resend."""
    delete_expired_otps()
    email = body.email.lower().strip()

    # Verify user exists in Supabase
    sb_user = _get_supabase_user(email)
    if not sb_user:
        raise HTTPException(
            status_code=400,
            detail="No account associated with this email address."
        )

    rec = get_otp_record(email)
    now = datetime.now(timezone.utc)
    
    resend_count = 1
    if rec:
        updated_at = datetime.fromisoformat(rec["updated_at"].replace("Z", "+00:00"))
        if rec["resend_count"] >= OTP_MAX_RESENDS:
            if now - updated_at < timedelta(minutes=15):
                raise HTTPException(
                    status_code=429,
                    detail="Too many password reset requests. Please try again after 15 minutes."
                )
            else:
                resend_count = 1
        else:
            if now - updated_at < timedelta(minutes=15):
                resend_count = rec["resend_count"] + 1
            else:
                resend_count = 1

    otp = generate_otp()
    hashed_otp = hash_otp(otp)
    expires_at = now + timedelta(minutes=OTP_EXPIRY_MINUTES)
    
    saved = save_otp_record(email, hashed_otp, expires_at, resend_count)
    if not saved:
        raise HTTPException(status_code=500, detail="Database write failure.")

    sent = send_password_reset_email(email, otp)
    if not sent:
        raise HTTPException(status_code=500, detail="Failed to dispatch password reset email.")

    return {"message": "OTP_SENT"}


@router.post("/reset-password")
@limiter.limit("10/minute")
def reset_password(body: ResetPasswordRequest, request: Request) -> dict[str, Any]:
    """Verifies the password reset OTP and updates user password in Supabase."""
    delete_expired_otps()
    email = body.email.lower().strip()
    otp = body.otp.strip()
    new_password = body.new_password

    rec = get_otp_record(email)
    if not rec:
        raise HTTPException(status_code=400, detail="No reset session found. Please request another code.")

    now = datetime.now(timezone.utc)
    updated_at = datetime.fromisoformat(rec["updated_at"].replace("Z", "+00:00"))
    expires_at = datetime.fromisoformat(rec["expires_at"].replace("Z", "+00:00"))

    # Lockout check
    if rec["attempts"] >= OTP_MAX_ATTEMPTS:
        if now - updated_at < timedelta(minutes=15):
            raise HTTPException(
                status_code=429,
                detail="Verification locked due to too many failed attempts. Please try again in 15 minutes."
            )
        else:
            try:
                get_supabase().table("email_verifications").update({"attempts": 0}).eq("email", email).execute()
                rec["attempts"] = 0
            except Exception:
                pass

    # Expiry check
    if now > expires_at:
        raise HTTPException(status_code=400, detail="Reset code has expired. Please request a new one.")

    # OTP check
    if not _verify_otp_securely(otp, rec["otp_hash"]):
        attempts = increment_attempts(email)
        remaining = OTP_MAX_ATTEMPTS - attempts
        if remaining <= 0:
            raise HTTPException(
                status_code=429,
                detail="Reset locked due to too many failed attempts. Please try again in 15 minutes."
            )
        raise HTTPException(
            status_code=400,
            detail=f"Invalid reset code. {remaining} attempt(s) remaining."
        )

    # Success -> Find user in Supabase
    sb_user = _get_supabase_user(email)
    user_id = _get_user_id(sb_user)

    if not sb_user or not user_id:
        raise HTTPException(status_code=400, detail="User account not found on auth server.")

    try:
        # Update user password and mark email confirmed via admin client
        get_supabase().auth.admin.update_user_by_id(
            user_id,
            {"password": new_password, "email_confirm": True}
        )
        
        # Log the user in to establish a new session
        auth_resp = get_supabase().auth.sign_in_with_password({
            "email": email,
            "password": new_password
        })

        # Clean up database record
        get_supabase().table("email_verifications").delete().eq("email", email).execute()

        session_data = {}
        if hasattr(auth_resp, "session") and auth_resp.session:
            session = auth_resp.session
            session_data = {
                "access_token": session.access_token,
                "refresh_token": session.refresh_token,
                "expires_in": session.expires_in,
                "token_type": session.token_type,
                "user": auth_resp.user.dict() if hasattr(auth_resp, "user") and hasattr(auth_resp.user, "dict") else {}
            }
        elif isinstance(auth_resp, dict) and "session" in auth_resp:
            session_data = auth_resp["session"]
        else:
            session_data = {"raw": str(auth_resp)}

        return {"message": "PASSWORD_RESET_SUCCESS", "session": session_data}
    except Exception as e:
        logger.error("Failed to update password in Supabase: %s", e)
        raise HTTPException(status_code=500, detail=f"Database sync failure: {e}")


@router.post("/check-verification")
@limiter.limit("60/minute")
def check_verification(body: CheckVerificationRequest, request: Request) -> dict[str, bool]:
    """Returns verification status details for UI transitions."""
    email = body.email.lower().strip()
    
    # Check verification table first
    rec = get_otp_record(email)
    
    # Check Supabase Auth
    sb_user = _get_supabase_user(email)
    user_exists = sb_user is not None
    user_verified = _is_user_verified(sb_user)

    if rec and not user_verified:
        return {"verified": False, "exists": True}
    
    return {"verified": user_verified, "exists": user_exists}


@router.post("/email/test")
@limiter.limit("5/minute")
def test_email(body: TestEmailRequest, request: Request, _auth_user: str = Depends(require_admin_or_verified_user)) -> dict[str, str]:
    """Sends a mock test email to check Resend configuration."""
    sent = send_verification_email(body.email, "123456")
    if not sent:
        raise HTTPException(status_code=500, detail="Resend dispatch failed.")
    return {"message": "Test email sent successfully."}
