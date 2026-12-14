"""
rss_collector.py
----------------
Fetches Reddit RSS feeds for all configured subreddits with aggressive
rate-limit avoidance and error hardening.

Anti-429 strategy (hardened):
  1. Exponential backoff (10s, 30s, 90s) up to 3 attempts.
  2. Respect Retry-After headers from Reddit.
  3. Cooldown subreddits for 2 hours on 3 consecutive 429s.
  4. Adaptive collection using configurable fair subset selection.
  5. Detailed request metrics & /health exposure.
"""

from __future__ import annotations

import hashlib
import logging
import random
import time
from datetime import datetime, timezone
from typing import Any
import re

import feedparser
import requests

from backend.config import (
    RSS_FEED_TEMPLATE,
    RSS_LIMIT,
    REQUEST_TIMEOUT,
    SUBREDDITS,
)
import backend.config as config

RSS_MAX_RETRIES: int = config.RSS_MAX_RETRIES
RSS_INITIAL_BACKOFF: float = config.RSS_INITIAL_BACKOFF
RSS_MAX_BACKOFF: float = config.RSS_MAX_BACKOFF
RSS_SUBREDDITS_PER_RUN: int = config.RSS_SUBREDDITS_PER_RUN
RSS_COOLDOWN_MINUTES: int = config.RSS_COOLDOWN_MINUTES


logger = logging.getLogger(__name__)

# Toggle to switch between combined RSS (new) and per-subreddit RSS (old)
USE_COMBINED_RSS: bool = True

# Hard wall-clock ceiling for collect_all() — keeps pipeline under 5 minutes.
MAX_RUN_SECONDS: int = 4 * 60 + 30  # 4 min 30 s (leaves 30 s headroom)

# Target success-rate threshold for the summary status line.
SUCCESS_RATE_TARGET: float = 0.80  # 80 %

# ---------------------------------------------------------------------------
# State tracking for cooldowns and metrics
# ---------------------------------------------------------------------------

class SubredditState:
    def __init__(self, name: str):
        self.name: str = name
        self.consecutive_429s: int = 0
        self.cooldown_until: float | None = None
        self.last_attempt_time: float | None = None
        self.last_success_time: float | None = None

class CollectorMetrics:
    def __init__(self):
        self.rss_requests: int = 0
        self.rss_successes: int = 0
        self.rss_failures: int = 0
        self.count_429: int = 0
        self.count_403: int = 0
        self.cooldown_count: int = 0
        self.total_response_time: float = 0.0
        self.last_successful_fetch: float | None = None

    def get_average_response_time(self) -> float:
        if self.rss_requests == 0:
            return 0.0
        return self.total_response_time / self.rss_requests

    def record_request(self, status_code: int | None, response_time: float, success: bool):
        self.rss_requests += 1
        self.total_response_time += response_time
        if success:
            self.rss_successes += 1
            self.last_successful_fetch = time.time()
        else:
            self.rss_failures += 1
            
        if status_code == 429:
            self.count_429 += 1
        elif status_code == 403:
            self.count_403 += 1

SUBREDDIT_STATES: dict[str, SubredditState] = {}
METRICS = CollectorMetrics()

def get_subreddit_state(subreddit: str) -> SubredditState:
    key = subreddit.lower().strip()
    if key not in SUBREDDIT_STATES:
        SUBREDDIT_STATES[key] = SubredditState(subreddit)
    return SUBREDDIT_STATES[key]

# ---------------------------------------------------------------------------
# User-Agent pool — 3 compliant Reddit crawler UAs rotated sequentially
# ---------------------------------------------------------------------------
_USER_AGENTS: list[str] = [
    "script:signal-radar:v1.0 (by /u/signalradar)",
    "script:signal-radar-leads:v1.0 (by /u/signalradar)",
    "script:signal-radar-monitor:v1.0 (by /u/signalradar)",
]

_ua_index = 0
_last_request_time = 0.0

def _get_next_ua() -> str:
    """Return the next User-Agent string in rotation."""
    global _ua_index
    ua = _USER_AGENTS[_ua_index]
    _ua_index = (_ua_index + 1) % len(_USER_AGENTS)
    return ua

def _build_headers(accept_header: str) -> dict[str, str]:
    """Build a realistic browser-like header set with a rotated UA and specific Accept header."""
    return {
        "User-Agent": _get_next_ua(),
        "Accept": accept_header,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "DNT": "1",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    }

def _execute_request(url: str, accept_header: str, request_type: str, timeout: float = REQUEST_TIMEOUT) -> requests.Response:
    """Execute a request with sequential UA rotation and a minimum 2 second rate-limiting delay."""
    global _last_request_time
    now = time.monotonic()
    elapsed = now - _last_request_time
    if elapsed < 2.0:
        time.sleep(2.0 - elapsed)
    
    headers = _build_headers(accept_header)
    logger.info("Request type: %s | UA used: %s", request_type, headers["User-Agent"])
    
    start_time = time.monotonic()
    status_code = None
    success = False
    try:
        response = requests.get(url, headers=headers, timeout=timeout)
        status_code = response.status_code
        success = (status_code == 200)
        return response
    finally:
        req_duration = time.monotonic() - start_time
        _last_request_time = time.monotonic()
        METRICS.record_request(status_code, req_duration, success)

# ---------------------------------------------------------------------------
# Exponential back-off helper
# ---------------------------------------------------------------------------
def get_backoff_delay(attempt_index: int) -> float:
    """Calculate the backoff delay for the given attempt index (0-indexed)."""
    delay = RSS_INITIAL_BACKOFF * (3.0 ** attempt_index)
    return min(RSS_MAX_BACKOFF, delay)

def parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    header_value = header_value.strip()
    if header_value.isdigit():
        return float(header_value)
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(header_value)
        now = datetime.now(timezone.utc)
        diff = (dt - now).total_seconds()
        return max(0.0, diff)
    except Exception:
        return None

# ---------------------------------------------------------------------------
# In-memory RSS response cache (30-minute TTL)
# ---------------------------------------------------------------------------
_CACHE_TTL_SECONDS: int = 30 * 60  # 30 minutes
_cache: dict[str, dict[str, Any]] = {}

def _cache_key(subreddit: str, limit: int) -> str:
    raw = f"{subreddit.lower()}:{limit}"
    return hashlib.md5(raw.encode()).hexdigest()

def _cache_get(subreddit: str, limit: int) -> list[dict[str, Any]] | None:
    """Return cached entries if still valid, else None."""
    key = _cache_key(subreddit, limit)
    entry = _cache.get(key)
    if entry and time.monotonic() < entry["expires_at"]:
        age_s = int(time.monotonic() - entry["cached_at"])
        logger.info(
            "Cache HIT  r/%s — returning %d cached entries (age %ds, TTL 30m).",
            subreddit,
            len(entry["entries"]),
            age_s,
        )
        return entry["entries"]
    return None

def _cache_set(subreddit: str, limit: int, entries: list[dict[str, Any]]) -> None:
    """Store entries in the cache with a 30-minute TTL."""
    key = _cache_key(subreddit, limit)
    now = time.monotonic()
    _cache[key] = {
        "entries": entries,
        "cached_at": now,
        "expires_at": now + _CACHE_TTL_SECONDS,
    }

def clear_cache() -> None:
    """Evict all cached RSS responses (useful for testing)."""
    _cache.clear()
    logger.info("RSS response cache cleared.")

# ---------------------------------------------------------------------------
# Error class
# ---------------------------------------------------------------------------
class RSSCollectorError(Exception):
    """Raised when a subreddit RSS feed cannot be fetched or parsed."""

# ---------------------------------------------------------------------------
# URL builder
# ---------------------------------------------------------------------------
def build_feed_url(subreddit: str, limit: int = RSS_LIMIT) -> str:
    """Return the Reddit RSS URL for *subreddit* with a limit query param."""
    base = RSS_FEED_TEMPLATE.format(subreddit=subreddit)
    return f"{base}?limit={limit}"

# ---------------------------------------------------------------------------
# Conversion helper
# ---------------------------------------------------------------------------
def _json_to_feed_entry(child: dict[str, Any]) -> dict[str, Any]:
    """Convert a Reddit JSON child post object to a mock feedparser entry."""
    data = child.get("data", {})
    created_utc = data.get("created_utc")
    published_parsed = None
    if created_utc:
        try:
            published_parsed = time.gmtime(created_utc)
        except Exception:
            pass

    permalink = data.get("permalink", "")
    link = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink

    return {
        "id": f"t3_{data.get('id', '')}",
        "link": link,
        "title": data.get("title", ""),
        "author": data.get("author", ""),
        "summary": data.get("selftext", ""),
        "published_parsed": published_parsed,
        "published": datetime.fromtimestamp(created_utc, timezone.utc).isoformat() if created_utc else "",
    }

# ---------------------------------------------------------------------------
# Single-feed fetcher — retry + fallback edition
# ---------------------------------------------------------------------------
def fetch_feed(
    subreddit: str,
    limit: int = RSS_LIMIT,
    *,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """
    Fetch and parse the RSS feed for a single subreddit with retry logic and JSON fallback.
    """
    # ── Cooldown check ───────────────────────────────────────────────────────
    state = get_subreddit_state(subreddit)
    now_time = time.time()
    if state.cooldown_until and now_time < state.cooldown_until:
        remaining = int(state.cooldown_until - now_time)
        logger.warning(
            "Subreddit r/%s is on COOLDOWN for %ds — skipping collection. Cooldown Activated: True",
            subreddit,
            remaining,
        )
        METRICS.cooldown_count += 1
        return [], "failed completely"
    
    if state.cooldown_until and now_time >= state.cooldown_until:
        logger.info("Cooldown expired for r/%s.", subreddit)
        state.cooldown_until = None
        state.consecutive_429s = 0

    # ── Cache check ──────────────────────────────────────────────────────────
    cached = _cache_get(subreddit, limit)
    if cached is not None:
        return cached, "succeeded first try"

    # ── Runtime budget guard ─────────────────────────────────────────────────
    if deadline is not None and time.monotonic() >= deadline:
        logger.warning("Runtime budget exceeded — skipping r/%s.", subreddit)
        return [], "failed completely"

    url = build_feed_url(subreddit, limit)
    state.last_attempt_time = time.time()

    # Attempt RSS fetching (up to RSS_MAX_RETRIES attempts)
    entries = []
    status = "failed completely"

    for attempt in range(1, RSS_MAX_RETRIES + 1):
        if deadline is not None and time.monotonic() >= deadline:
            logger.warning("Runtime budget exceeded during RSS retry for r/%s.", subreddit)
            break

        logger.info(
            "Fetching RSS r/%s (attempt %d/%d)",
            subreddit,
            attempt,
            RSS_MAX_RETRIES,
        )

        try:
            response = _execute_request(url, accept_header="application/rss+xml, application/xml, text/xml", request_type="RSS")
            status_code = response.status_code

            logger.info("Subreddit: r/%s | Attempt: %d | Status Code: %d | Final Outcome: %s",
                        subreddit, attempt, status_code, "Pending" if attempt < RSS_MAX_RETRIES else "Failed")

            if status_code == 200:
                state.consecutive_429s = 0
                state.last_success_time = time.time()
                
                feed = feedparser.parse(response.content)
                if feed.bozo and not feed.entries:
                    bozo_exc = getattr(feed, "bozo_exception", "unknown parse error")
                    raise RSSCollectorError(f"Malformed RSS: {bozo_exc}")
                
                entries = list(feed.entries)
                _cache_set(subreddit, limit, entries)
                
                status = "succeeded first try" if attempt == 1 else "succeeded after retry"
                logger.info("r/%s — fetched %d RSS entries (%s). Final Outcome: Success.", subreddit, len(entries), status)
                return entries, status
            
            elif status_code == 429:
                state.consecutive_429s += 1
                if state.consecutive_429s >= 3:
                    cooldown_s = RSS_COOLDOWN_MINUTES * 60
                    state.cooldown_until = time.time() + cooldown_s
                    logger.warning("Subreddit r/%s received 3 consecutive 429s. Cooldown Activated: True. Cooldown until %s", 
                                   subreddit, datetime.fromtimestamp(state.cooldown_until, timezone.utc).isoformat())
                
                retry_after_hdr = response.headers.get("Retry-After")
                retry_after_delay = parse_retry_after(retry_after_hdr)
                
                if retry_after_delay is not None:
                    wait_time = retry_after_delay
                    logger.warning("Reddit returned Retry-After. Retry-After value: %.1f | Waiting exactly %.1fs...", wait_time, wait_time)
                else:
                    wait_time = get_backoff_delay(attempt - 1)
                    logger.warning("HTTP 429: Retry Delay: %.1fs...", wait_time)
                
                if attempt < RSS_MAX_RETRIES:
                    time.sleep(wait_time)
            
            elif status_code == 403:
                logger.warning("HTTP 403 received for r/%s.", subreddit)
                wait_time = get_backoff_delay(attempt - 1)
                if attempt < RSS_MAX_RETRIES:
                    time.sleep(wait_time)
            
            else:
                wait_time = get_backoff_delay(attempt - 1)
                if attempt < RSS_MAX_RETRIES:
                    time.sleep(wait_time)

        except Exception as exc:
            logger.warning(
                "RSS attempt %d/%d failed on r/%s: %s",
                attempt,
                RSS_MAX_RETRIES,
                subreddit,
                exc,
            )
            if attempt < RSS_MAX_RETRIES:
                wait_time = get_backoff_delay(attempt - 1)
                time.sleep(wait_time)

    # RSS failed. Fall back to JSON endpoint
    if deadline is not None and time.monotonic() >= deadline:
        logger.warning("Runtime budget exceeded before JSON fallback for r/%s.", subreddit)
        return [], "failed completely"

    json_url = f"https://www.reddit.com/r/{subreddit}/new.json?limit=25"
    logger.info("RSS failed for r/%s. Falling back to JSON...", subreddit)

    for attempt in range(1, RSS_MAX_RETRIES + 1):
        if deadline is not None and time.monotonic() >= deadline:
            logger.warning("Runtime budget exceeded during JSON fallback for r/%s.", subreddit)
            break

        logger.info(
            "Fetching JSON fallback r/%s (attempt %d/%d)",
            subreddit,
            attempt,
            RSS_MAX_RETRIES,
        )

        try:
            response = _execute_request(json_url, accept_header="application/json", request_type="JSON")
            status_code = response.status_code

            logger.info("Subreddit: r/%s | JSON Attempt: %d | Status Code: %d | Final Outcome: %s",
                        subreddit, attempt, status_code, "Pending" if attempt < RSS_MAX_RETRIES else "Failed")

            if status_code == 200:
                state.consecutive_429s = 0
                state.last_success_time = time.time()
                
                json_data = response.json()
                children = json_data.get("data", {}).get("children", [])
                entries = []
                for child in children:
                    entries.append(_json_to_feed_entry(child))
                
                _cache_set(subreddit, limit, entries)
                logger.info("r/%s — fetched %d JSON entries via fallback. Final Outcome: Success.", subreddit, len(entries))
                return entries, "succeeded via json fallback"
            
            elif status_code == 429:
                state.consecutive_429s += 1
                if state.consecutive_429s >= 3:
                    cooldown_s = RSS_COOLDOWN_MINUTES * 60
                    state.cooldown_until = time.time() + cooldown_s
                    logger.warning("Subreddit r/%s received 3 consecutive 429s during JSON. Cooldown Activated: True. Cooldown until %s", 
                                   subreddit, datetime.fromtimestamp(state.cooldown_until, timezone.utc).isoformat())
                
                retry_after_hdr = response.headers.get("Retry-After")
                retry_after_delay = parse_retry_after(retry_after_hdr)
                
                if retry_after_delay is not None:
                    wait_time = retry_after_delay
                    logger.warning("Reddit returned Retry-After. Retry-After value: %.1f | Waiting exactly %.1fs...", wait_time, wait_time)
                else:
                    wait_time = get_backoff_delay(attempt - 1)
                    logger.warning("HTTP 429: Retry Delay: %.1fs...", wait_time)
                
                if attempt < RSS_MAX_RETRIES:
                    time.sleep(wait_time)
            
            elif status_code == 403:
                logger.warning("HTTP 403 received for r/%s during JSON fallback.", subreddit)
                wait_time = get_backoff_delay(attempt - 1)
                if attempt < RSS_MAX_RETRIES:
                    time.sleep(wait_time)
            else:
                wait_time = get_backoff_delay(attempt - 1)
                if attempt < RSS_MAX_RETRIES:
                    time.sleep(wait_time)

        except Exception as exc:
            logger.error("JSON fallback attempt %d/%d failed for r/%s: %s", attempt, RSS_MAX_RETRIES, subreddit, exc)
            if attempt < RSS_MAX_RETRIES:
                wait_time = get_backoff_delay(attempt - 1)
                time.sleep(wait_time)

    return [], "failed completely"

# ---------------------------------------------------------------------------
# Combined feed fetcher
# ---------------------------------------------------------------------------
def fetch_combined_feed(
    subreddits: list[str],
    limit: int = 100,
    *,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    """
    Fetch and parse the combined RSS feed for multiple subreddits.
    """
    if deadline is not None and time.monotonic() >= deadline:
        logger.warning("Runtime budget exceeded before combined RSS fetch.")
        return []

    combined_subs = "+".join(subreddits)
    url = f"https://www.reddit.com/r/{combined_subs}/new.rss?limit={limit}"
    
    logger.info("Fetching combined RSS feed: %s", url)
    
    for attempt in range(1, RSS_MAX_RETRIES + 1):
        if deadline is not None and time.monotonic() >= deadline:
            logger.warning("Runtime budget exceeded during combined RSS attempt.")
            break

        logger.info(
            "Fetching combined RSS feed (attempt %d/%d): %s",
            attempt,
            RSS_MAX_RETRIES,
            url,
        )

        try:
            response = _execute_request(url, accept_header="application/rss+xml, application/xml, text/xml", request_type="RSS")
            status_code = response.status_code
            
            logger.info("Combined RSS | Attempt: %d | Status Code: %d | Final Outcome: %s",
                        attempt, status_code, "Pending" if attempt < RSS_MAX_RETRIES else "Failed")

            if status_code == 200:
                for sub in subreddits:
                    state = get_subreddit_state(sub)
                    state.consecutive_429s = 0
                    state.last_success_time = time.time()
                
                feed = feedparser.parse(response.content)
                if feed.bozo and not feed.entries:
                    bozo_exc = getattr(feed, "bozo_exception", "unknown parse error")
                    logger.warning("Malformed combined RSS: %s", bozo_exc)
                    return []
                
                entries = list(feed.entries)
                logger.info("Combined RSS success: fetched %d entries. Final Outcome: Success.", len(entries))
                return entries
            
            elif status_code == 429:
                for sub in subreddits:
                    state = get_subreddit_state(sub)
                    state.consecutive_429s += 1
                    if state.consecutive_429s >= 3:
                        cooldown_s = RSS_COOLDOWN_MINUTES * 60
                        state.cooldown_until = time.time() + cooldown_s
                        logger.warning("Subreddit r/%s received 3 consecutive 429s from combined feed. Cooldown Activated: True. Cooldown until %s", 
                                       sub, datetime.fromtimestamp(state.cooldown_until, timezone.utc).isoformat())

                retry_after_hdr = response.headers.get("Retry-After")
                retry_after_delay = parse_retry_after(retry_after_hdr)
                
                if retry_after_delay is not None:
                    wait_time = retry_after_delay
                    logger.warning("Reddit returned Retry-After. Retry-After value: %.1f | Waiting exactly %.1fs...", wait_time, wait_time)
                else:
                    wait_time = get_backoff_delay(attempt - 1)
                    logger.warning("HTTP 429: Retry Delay: %.1fs...", wait_time)
                
                if attempt < RSS_MAX_RETRIES:
                    time.sleep(wait_time)
            
            elif status_code == 403:
                logger.warning("HTTP 403 received for combined RSS feed.")
                wait_time = get_backoff_delay(attempt - 1)
                if attempt < RSS_MAX_RETRIES:
                    time.sleep(wait_time)
            else:
                wait_time = get_backoff_delay(attempt - 1)
                if attempt < RSS_MAX_RETRIES:
                    time.sleep(wait_time)

        except Exception as exc:
            logger.error("Combined RSS fetch attempt %d/%d failed: %s", attempt, RSS_MAX_RETRIES, exc)
            if attempt < RSS_MAX_RETRIES:
                wait_time = get_backoff_delay(attempt - 1)
                time.sleep(wait_time)

    return []

# ---------------------------------------------------------------------------
# Batch collector
# ---------------------------------------------------------------------------
def collect_all(
    subreddits: list[str] | None = None,
    limit: int = RSS_LIMIT,
    min_delay: float = 5.0,
    max_delay: float = 12.0,
    max_run_seconds: int = MAX_RUN_SECONDS,
) -> tuple[list[dict[str, Any]], dict[str, int], int]:
    """
    Fetch RSS feeds for every subreddit in the watchlist or a subset.
    """
    run_start = time.monotonic()
    deadline = run_start + max_run_seconds

    # ── Adaptive Collection subset selection ──────────────────────────────────
    if subreddits is None:
        active_subreddits = []
        now_time = time.time()
        for sub in SUBREDDITS:
            state = get_subreddit_state(sub)
            if state.cooldown_until and now_time < state.cooldown_until:
                METRICS.cooldown_count += 1
                logger.info("r/%s is in cooldown (expires in %ds) — skipping for this cycle. Cooldown Activated: True", 
                            sub, int(state.cooldown_until - now_time))
                continue
            active_subreddits.append(sub)

        if not active_subreddits:
            logger.warning("All subreddits are currently in cooldown! Nothing to collect.")
            return [], {}, 0

        # Sort remaining subreddits by last_attempt_time (oldest first).
        # Shuffle first so equal elements (like None) are random.
        random.shuffle(active_subreddits)
        active_subreddits.sort(key=lambda s: get_subreddit_state(s).last_attempt_time or 0.0)

        # Select subset
        subset_size = min(len(active_subreddits), RSS_SUBREDDITS_PER_RUN)
        targets = active_subreddits[:subset_size]
        logger.info("Adaptive Collection: selected subset of %d subreddits out of %d active: %s", 
                    subset_size, len(active_subreddits), targets)
    else:
        # Explicit subreddits passed in (mostly for testing)
        targets = []
        for sub in subreddits:
            state = get_subreddit_state(sub)
            if state.cooldown_until and time.time() < state.cooldown_until:
                METRICS.cooldown_count += 1
                logger.info("r/%s is in cooldown — skipping explicitly requested collection.", sub)
                continue
            targets.append(sub)

    if not targets:
        return [], {}, 0

    # Update attempt times for selected targets
    for sub in targets:
        get_subreddit_state(sub).last_attempt_time = time.time()

    if USE_COMBINED_RSS:
        logger.info("Running RSS collection using combined multi-subreddit strategy...")
        combined_limit = 100
        
        raw_entries = fetch_combined_feed(targets, limit=combined_limit, deadline=deadline)
        
        if raw_entries:
            processed_entries = []
            counts_per_sub = {sub: 0 for sub in targets}
            sub_map = {sub.lower(): sub for sub in targets}
            
            for entry in raw_entries:
                sub_resolved = None
                
                tags = entry.get("tags", [])
                if tags and isinstance(tags, list):
                    term = tags[0].get("term", "").lower()
                    if term in sub_map:
                        sub_resolved = sub_map[term]
                
                if not sub_resolved:
                    link = entry.get("link", "")
                    match = re.search(r"/r/([^/]+)/", link, re.IGNORECASE)
                    if match:
                        term = match.group(1).lower()
                        if term in sub_map:
                            sub_resolved = sub_map[term]
                
                if not sub_resolved:
                    if tags and isinstance(tags, list):
                        sub_resolved = tags[0].get("term", "")
                    else:
                        match = re.search(r"/r/([^/]+)/", link, re.IGNORECASE)
                        if match:
                            sub_resolved = match.group(1)
                
                if sub_resolved:
                    entry["_subreddit"] = sub_resolved
                    sub_key = sub_resolved.lower()
                    for sub in targets:
                        if sub.lower() == sub_key:
                            counts_per_sub[sub] += 1
                            break
                    processed_entries.append(entry)
            
            unique_post_ids = set()
            unique_entries = []
            for entry in processed_entries:
                post_id = entry.get("id") or entry.get("link")
                if post_id not in unique_post_ids:
                    unique_post_ids.add(post_id)
                    unique_entries.append(entry)
            
            elapsed = time.monotonic() - run_start
            
            print("--- RSS REPORT ---")
            print("Feed type: Combined RSS")
            print(f"Posts fetched: {len(processed_entries)}")
            print(f"Unique posts: {len(unique_entries)}")
            print(f"Collection runtime: {elapsed:.2f}s")
            print("------------------")
            
            logger.info("Entries per subreddit in combined feed:")
            for sub, count in counts_per_sub.items():
                logger.info("  r/%s: %d", sub, count)
                
            return unique_entries, counts_per_sub, 0
        else:
            logger.warning("Combined RSS feed returned 0 entries or failed. Falling back to per-subreddit collection.")

    # ── Fallback / Per-subreddit collection ───────────────────────────────────
    random.shuffle(targets)
    logger.info(
        "Collection starting (per-subreddit fallback) — %d subreddits (shuffled), limit=%d/sub, budget=%ds.",
        len(targets),
        limit,
        max_run_seconds,
    )

    raw_entries = []
    counts_per_sub = {}
    failed_subs: list[str] = []
    
    succeeded_first = 0
    succeeded_retry = 0
    succeeded_json = 0
    failed_completely = 0
    
    total = len(targets)

    for i, sub in enumerate(targets):
        if time.monotonic() >= deadline:
            logger.warning(
                "Runtime budget exhausted after %d/%d subreddits — skipping remaining.",
                i,
                total,
            )
            for remaining in targets[i:]:
                counts_per_sub[remaining] = 0
                failed_subs.append(remaining)
                failed_completely += 1
            break

        logger.info("[%d/%d] Processing r/%s...", i + 1, total, sub)

        try:
            entries, status = fetch_feed(sub, limit, deadline=deadline)
            
            if status == "succeeded first try":
                succeeded_first += 1
            elif status == "succeeded after retry":
                succeeded_retry += 1
            elif status == "succeeded via json fallback":
                succeeded_json += 1
            else:
                failed_completely += 1
                failed_subs.append(sub)

            for entry in entries:
                entry["_subreddit"] = sub
            raw_entries.extend(entries)
            counts_per_sub[sub] = len(entries)

        except Exception as exc:
            logger.error("Unexpected error on r/%s: %s", sub, exc)
            counts_per_sub[sub] = 0
            failed_subs.append(sub)
            failed_completely += 1

    total_feeds = len(targets)
    succeeded_total = succeeded_first + succeeded_retry + succeeded_json
    success_rate = round((succeeded_total / total_feeds * 100)) if total_feeds else 0
    failed_list_str = ", ".join(failed_subs) if failed_subs else "None"

    print("--- RSS REPORT ---")
    print(f"Total feeds:                {total_feeds}")
    print(f"Succeeded first try:        {succeeded_first}")
    print(f"Succeeded after retry:      {succeeded_retry}")
    print(f"Succeeded via JSON fallback:{succeeded_json}")
    print(f"Failed completely:          {failed_completely}")
    print(f"Success rate:               {success_rate}%")
    print(f"Failed subreddits:          {failed_list_str}")
    print("------------------")

    return raw_entries, counts_per_sub, failed_completely
