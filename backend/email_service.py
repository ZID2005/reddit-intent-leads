"""
email_service.py
----------------
Orchestrates transactional emails via Resend SDK with dark premium HTML templates.
"""

import logging
from datetime import datetime
import resend
from backend.config import RESEND_API_KEY, RESEND_FROM_EMAIL

logger = logging.getLogger(__name__)

if RESEND_API_KEY:
    resend.api_key = RESEND_API_KEY
else:
    logger.warning("RESEND_API_KEY is not configured. Email features will run in mock mode.")


def _get_base_template(title: str, content_html: str) -> str:
    """Return base dark theme HTML email template."""
    year = datetime.now().year
    return f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title}</title>
    <style>
        body {{
            background-color: #0c0f17;
            color: #f3f4f6;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            margin: 0;
            padding: 40px 10px;
        }}
        .container {{
            background-color: #161b26;
            border: 1px solid #2d3748;
            border-radius: 12px;
            max-width: 500px;
            margin: 0 auto;
            padding: 32px;
            text-align: center;
        }}
        .logo {{
            font-size: 26px;
            font-weight: 800;
            color: #adff2f; /* volt-lime color */
            margin-bottom: 28px;
            letter-spacing: 1.5px;
            text-transform: uppercase;
        }}
        h1 {{
            font-size: 22px;
            color: #ffffff;
            margin-bottom: 12px;
            font-weight: 700;
        }}
        p {{
            font-size: 15px;
            line-height: 1.6;
            color: #a0aec0;
            margin-bottom: 24px;
        }}
        .footer {{
            font-size: 12px;
            color: #718096;
            margin-top: 36px;
            border-top: 1px solid #2d3748;
            padding-top: 20px;
        }}
        .button {{
            display: inline-block;
            background-color: #adff2f;
            color: #0c0f17 !important;
            font-weight: bold;
            text-decoration: none;
            padding: 12px 28px;
            border-radius: 6px;
            margin: 20px 0;
            letter-spacing: 0.5px;
        }}
        .otp-box {{
            background-color: #0c0f17;
            border: 1px dashed #4a5568;
            border-radius: 8px;
            font-size: 36px;
            font-weight: 800;
            letter-spacing: 8px;
            color: #adff2f;
            padding: 18px;
            margin: 26px 0;
            display: inline-block;
            font-family: "Courier New", Courier, monospace;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="logo">SignalRadar</div>
        {content_html}
        <div class="footer">
            &copy; {year} SignalRadar. All rights reserved.
        </div>
    </div>
</body>
</html>
"""


def send_verification_email(email: str, otp: str) -> bool:
    """Send verification OTP email."""
    if not RESEND_API_KEY:
        logger.warning("[MOCK EMAIL] Verification OTP for %s: %s", email, otp)
        return True

    content = f"""
    <h1>Confirm your signup</h1>
    <p>Thank you for signing up for SignalRadar. Use the verification code below to verify your account. This code is valid for 10 minutes.</p>
    <div class="otp-box">{otp}</div>
    <p>If you did not request this verification, you can safely ignore this email.</p>
    """
    html_body = _get_base_template("Confirm your SignalRadar Signup", content)

    try:
        resend.Emails.send({
            "from": RESEND_FROM_EMAIL,
            "to": [email],
            "subject": "Verify your SignalRadar account",
            "html": html_body
        })
        logger.info("Verification email sent to %s.", email)
        return True
    except Exception as e:
        logger.error("Failed to send verification email to %s: %s", email, e)
        return False


def send_password_reset_email(email: str, otp: str) -> bool:
    """Send password reset verification OTP."""
    if not RESEND_API_KEY:
        logger.warning("[MOCK EMAIL] Password Reset OTP for %s: %s", email, otp)
        return True

    content = f"""
    <h1>Reset your password</h1>
    <p>We received a request to reset your SignalRadar password. Enter the code below to complete the password reset. This code is valid for 10 minutes.</p>
    <div class="otp-box">{otp}</div>
    <p>If you did not request a password reset, you can safely ignore this email and your password will remain secure.</p>
    """
    html_body = _get_base_template("Reset your SignalRadar Password", content)

    try:
        resend.Emails.send({
            "from": RESEND_FROM_EMAIL,
            "to": [email],
            "subject": "Reset your SignalRadar password",
            "html": html_body
        })
        logger.info("Password reset email sent to %s.", email)
        return True
    except Exception as e:
        logger.error("Failed to send password reset email to %s: %s", email, e)
        return False


def send_welcome_email(email: str) -> bool:
    """Send welcome onboarding email."""
    if not RESEND_API_KEY:
        logger.warning("[MOCK EMAIL] Welcome email for %s", email)
        return True

    content = """
    <h1>Welcome to SignalRadar!</h1>
    <p>Your email has been successfully verified, and your account is active.</p>
    <p>SignalRadar monitors social channels in real-time to find high-intent leads, scores them using AI, and generates tailored outreach drafts instantly.</p>
    <a href="http://localhost:5173" class="button">Go to Dashboard</a>
    """
    html_body = _get_base_template("Welcome to SignalRadar", content)

    try:
        resend.Emails.send({
            "from": RESEND_FROM_EMAIL,
            "to": [email],
            "subject": "Welcome to SignalRadar!",
            "html": html_body
        })
        logger.info("Welcome email sent to %s.", email)
        return True
    except Exception as e:
        logger.error("Failed to send welcome email to %s: %s", email, e)
        return False
