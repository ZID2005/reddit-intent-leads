"""
config.py
---------
Central configuration for the SignalRadar RSS pipeline.

All subreddit targets, environment loading, and shared constants live here.
Designed so future modules (Groq scorer, scheduler) only need to import
from this file to get everything they need.
"""

import os
from dotenv import load_dotenv

# Load .env from the project root (one level up from this backend/ folder)
load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "..", ".env"))

# ---------------------------------------------------------------------------
# Supabase credentials
# ---------------------------------------------------------------------------
SUPABASE_URL: str = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY: str = os.getenv("SUPABASE_KEY", "")

# ---------------------------------------------------------------------------
# Subreddit watchlist
# Organised by vertical so it's easy to add / remove later.
# ---------------------------------------------------------------------------
SUBREDDITS: list[str] = [
    # High-value commercial intent — primary targets
    "SaaS",
    "startups",
    "smallbusiness",
    "CRM",
    "marketing",
    "sales",
    "shopify",
    "ecommerce",
    "hubspot",
    "projectmanagement",
]

# ---------------------------------------------------------------------------
# RSS feed settings
# ---------------------------------------------------------------------------
# Reddit exposes a public RSS feed per subreddit at this URL pattern.
RSS_FEED_TEMPLATE: str = "https://www.reddit.com/r/{subreddit}/new.rss"

# How many posts to request per feed fetch (Reddit caps at 100).
RSS_LIMIT: int = 10

# HTTP request timeout in seconds.
REQUEST_TIMEOUT: float = 15.0


# ---------------------------------------------------------------------------
# Database table
# ---------------------------------------------------------------------------
POSTS_TABLE: str = "posts"
SCHEDULER_RUNS_TABLE: str = "scheduler_runs"

# ---------------------------------------------------------------------------
# Groq / AI scorer
# ---------------------------------------------------------------------------
GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL: str = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")

# ---------------------------------------------------------------------------
# Scheduler service
# ---------------------------------------------------------------------------
# Default run interval in hours (configurable at runtime via API).
SCHEDULER_INTERVAL_HOURS: int = int(os.getenv("SCHEDULER_INTERVAL_HOURS", "6"))

# Allowed interval values exposed to the UI.
SCHEDULER_VALID_INTERVALS: tuple[int, ...] = (1, 3, 6, 12, 24)

# Port the FastAPI scheduler HTTP server listens on.
SCHEDULER_API_PORT: int = int(os.getenv("SCHEDULER_API_PORT", "8000"))

# ---------------------------------------------------------------------------
# SignalRadar 2.0 multi-source intelligence scheduler (zero-cost APIs)
# ---------------------------------------------------------------------------
INTELLIGENCE_SCHEDULER_ENABLED: bool = os.getenv("INTELLIGENCE_SCHEDULER_ENABLED", "true").lower() in ("1", "true", "yes")
INTELLIGENCE_INTERVAL_HOURS: int = int(os.getenv("INTELLIGENCE_INTERVAL_HOURS", "12"))
INTELLIGENCE_WORKSPACE_ID: str = os.getenv("INTELLIGENCE_WORKSPACE_ID", "synthetic-demo").strip() or "synthetic-demo"
INTELLIGENCE_PROJECT_ID: str = os.getenv("INTELLIGENCE_PROJECT_ID", "design-approvals").strip() or "design-approvals"
INTELLIGENCE_QUERY: str = os.getenv("INTELLIGENCE_QUERY", "client approval").strip() or "client approval"
INTELLIGENCE_SE_SITE: str = os.getenv("INTELLIGENCE_SE_SITE", "pm").strip() or "pm"
INTELLIGENCE_FETCH_LIMIT: int = max(1, min(20, int(os.getenv("INTELLIGENCE_FETCH_LIMIT", "5"))))
INTELLIGENCE_SCORE_LIMIT: int = max(0, min(20, int(os.getenv("INTELLIGENCE_SCORE_LIMIT", "6"))))
INTELLIGENCE_SCORE_SLEEP_SECONDS: float = max(0.0, float(os.getenv("INTELLIGENCE_SCORE_SLEEP_SECONDS", "12.0")))
INTELLIGENCE_SCORE_MAX_TOKENS: int = max(1000, int(os.getenv("INTELLIGENCE_SCORE_MAX_TOKENS", "10000")))

# ---------------------------------------------------------------------------
# Telegram live polling worker (auto-skips if a public webhook URL is set)
# ---------------------------------------------------------------------------
TELEGRAM_POLLING_ENABLED: bool = os.getenv("TELEGRAM_POLLING_ENABLED", "true").lower() in ("1", "true", "yes")

# ---------------------------------------------------------------------------
# Reddit RSS Collector Settings
# ---------------------------------------------------------------------------
RSS_MAX_RETRIES: int = int(os.getenv("RSS_MAX_RETRIES", "3"))
RSS_INITIAL_BACKOFF: float = float(os.getenv("RSS_INITIAL_BACKOFF", "10.0"))
RSS_MAX_BACKOFF: float = float(os.getenv("RSS_MAX_BACKOFF", "90.0"))
RSS_SUBREDDITS_PER_RUN: int = int(os.getenv("RSS_SUBREDDITS_PER_RUN", "5"))
RSS_COOLDOWN_MINUTES: int = int(os.getenv("RSS_COOLDOWN_MINUTES", "120"))

# ---------------------------------------------------------------------------
# Resend Email & OTP Settings
# ---------------------------------------------------------------------------
RESEND_API_KEY: str = os.getenv("RESEND_API_KEY", "")
RESEND_FROM_EMAIL: str = os.getenv("RESEND_FROM_EMAIL", "onboarding@resend.dev")
OTP_EXPIRY_MINUTES: int = int(os.getenv("OTP_EXPIRY_MINUTES", "10"))
OTP_MAX_ATTEMPTS: int = int(os.getenv("OTP_MAX_ATTEMPTS", "5"))
OTP_MAX_RESENDS: int = int(os.getenv("OTP_MAX_RESENDS", "3"))




# ---------------------------------------------------------------------------
# Startup validation (Fail fast)
# ---------------------------------------------------------------------------
# Skip validation during pytest runs to avoid breaking unit tests
if not os.getenv("PYTEST_CURRENT_TEST"):
    _missing = []
    if not SUPABASE_URL:
        _missing.append("SUPABASE_URL")
    if not SUPABASE_KEY:
        _missing.append("SUPABASE_KEY")
    if not GROQ_API_KEY:
        _missing.append("GROQ_API_KEY")
    if _missing:
        raise ValueError(
            f"CRITICAL STARTUP ERROR: Required environment variable(s) missing: {', '.join(_missing)}. "
            "Please configure your .env file at the project root."
        )

# ---------------------------------------------------------------------------
# Production CORS Allowed Origins
# ---------------------------------------------------------------------------
_origins_raw = os.getenv("ALLOWED_ORIGINS", "")
ALLOWED_ORIGINS: list[str] = [
    origin.strip() for origin in _origins_raw.split(",") if origin.strip()
]
if not ALLOWED_ORIGINS:
    ALLOWED_ORIGINS = ["*"]


