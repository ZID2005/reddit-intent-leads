# SignalRadar 2.0

Evidence-backed, multi-source market intelligence and lead-discovery workspace built on top of the original Reddit intent lead pipeline.

## Verified Stack

- **Frontend:** React 19, Vite, TypeScript, Tailwind CSS (`frontend/`)
  - Original lead-discovery workflow preserved (`/dashboard`, `/pipeline`, `/analytics`, `/saved`, `/contacts`, `/profile`)
  - SignalRadar 2.0 Intelligence workspace (`/intelligence`: Opportunities, Signals, Alternatives, Validation, Telegram Alerts, Settings / Health) with **project switcher**, **dynamic per-user Tracked Topics**, and **automated refresh controls**
- **Backend API & Scheduler:** Python, FastAPI, APScheduler, slowapi (`backend/app_entry.py`, `backend/scheduler.py`, `backend/intelligence_scheduler.py`) — runs both the legacy Reddit RSS job and the multi-topic zero-cost HN + Stack Exchange -> Phase 2 -> cluster -> auto-alert loop
- **Ingestion (Phase 1, 6, 7 & 10):** Canonical `source_observations` & `source_connections` contract, policy-gated adapters, CSV/JSON fixture importer (`backend/sources/`, `backend/import_fixture.py`), plus zero-cost live **Hacker News (Algolia API)** (`backend/sources/hn_adapter.py`, `backend/import_hn.py` with `--exact-phrase`, `--title-only`, `--min-body-chars`) and **Stack Exchange API** (`backend/sources/stackexchange_adapter.py`, `backend/import_stackexchange.py`) read-only adapters
- **Dynamic Multi-Topic Tracking (Phase 10):** Per-workspace `project_topics` table (`008_workspace_topics.sql`, `backend/intelligence/topic_store.py`) lets every user track multiple niches simultaneously, pause/switch focus day-to-day, and run targeted `Scan Now` refreshes with zero `.env` changes
- **Scoring & Evidence (Phase 2):** Versioned multi-dimension Pydantic scorer (`relevance`, `pain_severity`, `urgency`, `purchase_intent` nullable + verbatim quote verification + token budget cap + `Retry-After` backoff) via Groq (`qwen/qwen3.8-27b` default) or any OpenAI-compatible endpoint (`backend/intelligence/`, `backend/score_observations.py`)
- **Clustering (Phase 3):** Deterministic topic/similarity clusters with dynamic niche titles, duplicate copy exclusion, counterevidence, alternatives labeled as user-reported claims, save/merge/split with history (`backend/intelligence/clustering.py`, `backend/intelligence_router.py`)
- **Validation & Telegram Alerts (Phase 4 & 9):** Consent-gated hypothesis/interview/go-no-go tracker + opt-in Telegram bot (`backend/notifications/telegram_service.py`, `backend/notifications/telegram_poller.py`) with redesigned HTML alert cards, score bars, monospace pills, live local long-polling, instant `answerCallbackQuery` toasts + in-place button state flips (`Save` -> `Saved`), bookmark sync to `/intelligence`, auto-enqueued scheduler alerts (deduped by `(cluster.id, evidence_strength)`), and interactive commands (`/status`, `/digest`, `/pause`, `/resume`, `/help`, `/stop`)
- **Security & Isolation (Phase 5):** Verified Supabase Bearer JWT auth (`backend/auth_deps.py`), admin-key or JWT guards on scheduler/email-test endpoints, blocked unverified Pro self-upgrades, fail-closed usage checks, `TELEGRAM_WEBHOOK_SECRET`, and `workspaces` / `memberships` RLS (`20/20` public tables RLS-locked)
- **Database:** Supabase PostgreSQL with versioned additive migrations in `backend/migrations/` (`000`–`008`)

## Environment Variables (Backend `.env`)

Required:
- `SUPABASE_URL`
- `SUPABASE_KEY` (`service_role` key)
- `GROQ_API_KEY` (default LLM provider)

Optional:
- `GROQ_MODEL` / `GROQ_MODEL_V2` (default `qwen/qwen3.8-27b`)
- `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` (optional OpenAI-compatible provider override)
- `SCHEDULER_ADMIN_KEY` (optional admin key for `POST /api/scheduler/run`, `/config`, and `/api/auth/email/test`)
- `TELEGRAM_BOT_TOKEN` (server-side only; runs in mock mode when unset)
- `TELEGRAM_POLLING_ENABLED` (default `true`; auto-skips if a public webhook URL is configured)
- `TELEGRAM_WEBHOOK_SECRET` (required header verification via `X-Telegram-Bot-Api-Secret-Token` in webhook mode)
- `INTELLIGENCE_SCHEDULER_ENABLED` (default `true`), `INTELLIGENCE_INTERVAL_HOURS` (default `12`), `INTELLIGENCE_QUERY` (fallback if no `project_topics` rows exist), `INTELLIGENCE_SE_SITE` (default `pm`)
- `RESEND_API_KEY`, `RESEND_FROM_EMAIL`
- `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` (deferred until billing is activated)
- `SCHEDULER_API_PORT` (default `8000`), `APP_ENV` (default `development`), `ALLOWED_ORIGINS`

Frontend (`frontend/.env`):
- `VITE_SUPABASE_URL`, `VITE_SUPABASE_ANON_KEY`, `VITE_SCHEDULER_API_URL`
- Optional dev override: `VITE_DEV_FORCE_PRO=true` (disabled by default)

## Local Workflows

```bash
# Backend deps & server (root requirements.txt includes backend/requirements.txt)
pip install -r requirements.txt
python -m backend.app_entry

# Replayable synthetic import, zero-cost live HN / Stack Exchange imports & v2 scoring
python -m backend.import_fixture backend/fixtures/synthetic_observations.json --store memory
python -m backend.import_hn --query "client approval" --exact-phrase --tags story --limit 5 --store memory
python -m backend.import_stackexchange --query "client approval" --site pm --limit 5 --store memory
python -m backend.score_observations --workspace synthetic-demo --project design-approvals --limit 10

# Frontend dev & build
cd frontend && npm install && npm run build

# Offline test suite
python -m pytest -v
```

## Migrations (`backend/migrations/`)

1. `000_baseline_supabase_fixes.sql` — removes `anon` policies, creates `email_verifications`, `subscriptions`, `usage_tracking`, `daily_usage`
2. `001_source_observations.sql` — `source_connections`, `source_observations`
3. `002_scoring_and_evidence.sql` — `analysis_runs`, `signal_scores`, `evidence_refs`
4. `003_problem_clusters.sql` — `problem_clusters`, `cluster_members`
5. `004_validation_and_telegram.sql` — `validation_tests`, `user_feedback`, `notification_preferences`, `notification_outbox`
6. `005_workspaces_and_rls.sql` — `workspaces`, `memberships` (seeds `synthetic-demo`)
7. `006_add_hacker_news_source.sql` — adds `'hacker_news'` to `source_type` check constraints
8. `007_add_stack_exchange_source.sql` — adds `'stack_exchange'` to `source_type` check constraints
9. `008_workspace_topics.sql` — `project_topics` for dynamic per-user / multi-niche tracking (seeds `synthetic-demo / design-approvals`)

## Known Limitations

- Legacy `public.posts` remains a shared feed across `authenticated` users (no `user_id` column yet); v2 tables (`source_observations`, `signal_scores`, `problem_clusters`, `validation_tests`, etc.) are workspace-isolated and default-deny for client keys.
- `synthetic-demo` has no assigned owner; access it via `SCHEDULER_ADMIN_KEY` or assign a membership row in `public.memberships`.
- LinkedIn has been removed from the active roadmap. X/Twitter official API is pay-per-use (`$0.005/post read`) with no free tier, and unauthorized scraping is intentionally excluded; use `hacker_news` (official free Algolia API), `stack_exchange` (official free v2.3 API), or first-party CSV/JSON imports for zero-cost research.
- Groq free tier enforces org-level RPM/TPM limits (`~10 RPM / 8K TPM` on `qwen/qwen3.8-27b`); batch scoring automatically marks `429` items `failed_retryable` with capped backoff.
- Razorpay billing credentials are not configured in local `.env` (deferred by design).
- Research observation counts are sample signals only and must never be extrapolated to total market size.
