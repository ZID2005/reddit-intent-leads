# SignalRadar (Reddit Intent Leads)

Evidence-focused market intelligence and lead-discovery workspace built on Reddit RSS ingestion, LLM scoring, and a React dashboard.

## Verified Current Stack

- **Frontend:** React 19, Vite, TypeScript, Tailwind CSS (`frontend/`)
- **Backend API & Scheduler:** Python, FastAPI, APScheduler, slowapi (`backend/app_entry.py`, `backend/scheduler.py`)
- **Ingestion & Pre-filtering:** Reddit RSS collector (`backend/rss_collector.py`), parser (`backend/reddit_parser.py`), heuristic qualifier (`backend/lead_qualifier.py`)
- **Scoring:** Groq Chat Completions REST API (`app/scorer.py`)
- **Database & Auth:** Supabase PostgreSQL & Auth (migrations in `backend/*.sql`)
- **Optional Integrations:** Resend transactional OTP email (`backend/email_service.py`), Razorpay billing (`backend/payment_router.py`)
- **Legacy Note:** `dashboard/app.py` is an empty placeholder from an earlier Streamlit prototype. `app/pipeline.py` and `app/database.py` are legacy modules kept alongside `run_pipeline.py` and `backend/database.py`.

## Local Development

### Backend

Install dependencies from `backend/requirements.txt` (not the root freeze file):

```bash
pip install -r backend/requirements.txt
python -m backend.app_entry
```

Copy `backend/.env.example` to `.env` at the project root and fill in required values (`SUPABASE_URL`, `SUPABASE_KEY`, `GROQ_API_KEY`). Optionally set `SCHEDULER_API_PORT` (default `8000`) and `APP_ENV` (default `development`).

### Frontend

```bash
cd frontend
npm install
npm run dev
```

Configure `frontend/.env` with `VITE_SUPABASE_URL`, `VITE_SUPABASE_ANON_KEY`, and `VITE_SCHEDULER_API_URL`.

### Tests & Checks

```bash
pytest -v
cd frontend && npm run build
```

## Status

Active baseline on branch `feat/signalradar-2`. Evolving incrementally toward SignalRadar 2.0 (see `DEPLOYMENT.md` for production deployment notes).
