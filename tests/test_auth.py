import unittest
from unittest.mock import patch, MagicMock
from datetime import datetime, timezone, timedelta
from starlette.requests import Request

from backend.otp_service import generate_otp, hash_otp
from backend.auth_router import (
    _verify_otp_securely,
    _is_user_verified,
    SignupRequest,
    VerifyOTPRequest,
    ResetPasswordRequest,
)

def build_mock_request():
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth",
        "headers": [],
    }
    return Request(scope)

class TestAuthOTP(unittest.TestCase):
    def test_otp_generation(self):
        otp = generate_otp()
        self.assertEqual(len(otp), 6)
        self.assertTrue(otp.isdigit())
        
        # Test random distribution (no static OTPs)
        otp2 = generate_otp()
        self.assertNotEqual(otp, otp2)

    def test_otp_hashing(self):
        otp = "123456"
        h1 = hash_otp(otp)
        h2 = hash_otp(otp)
        self.assertEqual(h1, h2)
        self.assertNotEqual(h1, otp)

    def test_secure_otp_verification(self):
        stored_hash = hash_otp("987654")
        self.assertTrue(_verify_otp_securely("987654", stored_hash))
        self.assertFalse(_verify_otp_securely("111111", stored_hash))

    def test_user_verified_check(self):
        # Case 1: None
        self.assertFalse(_is_user_verified(None))
        
        # Case 2: Dict unconfirmed
        self.assertFalse(_is_user_verified({"email": "test@test.com", "email_confirmed_at": None}))
        
        # Case 3: Dict confirmed
        self.assertTrue(_is_user_verified({"email": "test@test.com", "email_confirmed_at": "2026-07-17T00:00:00Z"}))
        
        # Case 4: Object unconfirmed
        obj_unconfirmed = MagicMock()
        obj_unconfirmed.email_confirmed_at = None
        self.assertFalse(_is_user_verified(obj_unconfirmed))
        
        # Case 5: Object confirmed
        obj_confirmed = MagicMock()
        obj_confirmed.email_confirmed_at = "2026-07-17T00:00:00Z"
        self.assertTrue(_is_user_verified(obj_confirmed))

    @patch("backend.auth_router.delete_expired_otps")
    @patch("backend.auth_router._get_supabase_user")
    @patch("backend.auth_router.get_otp_record")
    @patch("backend.auth_router.save_otp_record")
    @patch("backend.auth_router.send_verification_email")
    def test_signup_already_verified(self, mock_send, mock_save, mock_get_rec, mock_get_user, mock_cleanup):
        from fastapi import HTTPException
        # Mock user that already exists and is verified
        mock_user = {"email": "verified@test.com", "email_confirmed_at": "2026-07-17T00:00:00Z"}
        mock_get_user.return_value = mock_user
        
        req = SignupRequest(email="verified@test.com", password="securepassword123")
        
        from backend.auth_router import signup
        with self.assertRaises(HTTPException) as ctx:
            signup(req, build_mock_request())
        
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("already registered and verified", ctx.exception.detail)

    @patch("backend.auth_router.delete_expired_otps")
    @patch("backend.auth_router._get_supabase_user")
    @patch("backend.auth_router.get_otp_record")
    @patch("backend.auth_router.save_otp_record")
    @patch("backend.auth_router.send_verification_email")
    def test_signup_resend_rate_limit(self, mock_send, mock_save, mock_get_rec, mock_get_user, mock_cleanup):
        from fastapi import HTTPException
        # Mock user does not exist
        mock_get_user.return_value = None
        
        # Mock existing record with max resends within 15 mins
        now = datetime.now(timezone.utc)
        mock_get_rec.return_value = {
            "email": "rate@test.com",
            "resend_count": 3,
            "updated_at": now.isoformat()
        }
        
        req = SignupRequest(email="rate@test.com", password="securepassword123")
        
        from backend.auth_router import signup
        with self.assertRaises(HTTPException) as ctx:
            signup(req, build_mock_request())
            
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertIn("Too many verification requests", ctx.exception.detail)

    @patch("backend.auth_router.mark_verified")
    @patch("backend.auth_router.delete_expired_otps")
    @patch("backend.auth_router.get_otp_record")
    @patch("backend.auth_router.get_supabase")
    @patch("backend.auth_router._get_supabase_user")
    @patch("backend.auth_router.send_welcome_email")
    def test_verify_otp_success(self, mock_welcome, mock_get_user, mock_supabase, mock_get_rec, mock_cleanup, mock_mark_verified):
        # Mock verification record
        future = datetime.now(timezone.utc) + timedelta(minutes=10)
        mock_get_rec.return_value = {
            "email": "verify@test.com",
            "otp_hash": hash_otp("123456"),
            "expires_at": future.isoformat(),
            "attempts": 0,
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        
        # Mock Supabase clients
        mock_client = MagicMock()
        mock_supabase.return_value = mock_client
        
        # Mock user is not found first (needs to be created)
        mock_get_user.return_value = None
        
        # Mock auth responses
        mock_client.auth.admin.create_user.return_value = {"id": "user-uuid"}
        
        mock_session_resp = MagicMock()
        mock_session = MagicMock()
        mock_session.access_token = "token123"
        mock_session.refresh_token = "refresh123"
        mock_session.expires_in = 3600
        mock_session.token_type = "bearer"
        mock_session_resp.session = mock_session
        mock_session_resp.user = MagicMock()
        mock_session_resp.user.dict.return_value = {"id": "user-uuid"}
        
        mock_client.auth.sign_in_with_password.return_value = mock_session_resp
        
        req = VerifyOTPRequest(email="verify@test.com", otp="123456", password="password123")
        
        from backend.auth_router import verify_otp
        res = verify_otp(req, build_mock_request())
        
        self.assertEqual(res["message"], "VERIFIED")
        self.assertEqual(res["session"]["access_token"], "token123")
        self.assertTrue(mock_client.auth.admin.create_user.called)


if __name__ == "__main__":
    unittest.main()
