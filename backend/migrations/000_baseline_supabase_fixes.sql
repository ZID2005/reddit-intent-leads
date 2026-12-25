-- ===========================================================================
-- 000_baseline_supabase_fixes.sql
-- SignalRadar 2.0 — Step 1b: Baseline Supabase Security & Missing Tables
-- ===========================================================================
-- Safe, idempotent, non-destructive migration for project `reddit-intent-leads`.
--   * Does NOT delete, modify, or truncate any rows in `posts` or `scheduler_runs`.
--   * Removes wide-open `anon` policies on `posts` and `scheduler_runs`.
--   * Creates the 4 missing tables expected by existing backend routers:
--       email_verifications, subscriptions (+ razorpay_payment_id),
--       usage_tracking, daily_usage.
--   * Supersedes the unversioned scripts:
--       backend/scheduler_migration.sql (RLS portion)
--       backend/supabase_security_rls.sql
--       backend/email_verifications_migration.sql
--       backend/subscriptions_migration.sql
-- ===========================================================================

BEGIN;

-- ───────────────────────────────────────────────────────────────────────────
-- 1. Lock down RLS on public.posts (preserve authenticated + service_role)
-- ───────────────────────────────────────────────────────────────────────────
ALTER TABLE public.posts ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "public_select_posts" ON public.posts;
DROP POLICY IF EXISTS "public_update_posts" ON public.posts;
DROP POLICY IF EXISTS "authenticated_select_posts" ON public.posts;
DROP POLICY IF EXISTS "authenticated_update_posts" ON public.posts;
DROP POLICY IF EXISTS "Users can view posts" ON public.posts;
DROP POLICY IF EXISTS "Users can update posts" ON public.posts;
DROP POLICY IF EXISTS "Service role has full access to posts" ON public.posts;

CREATE POLICY "Users can view posts"
  ON public.posts
  FOR SELECT
  TO authenticated
  USING (true);

CREATE POLICY "Users can update posts"
  ON public.posts
  FOR UPDATE
  TO authenticated
  USING (true)
  WITH CHECK (true);

CREATE POLICY "Service role has full access to posts"
  ON public.posts
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 2. Lock down RLS on public.scheduler_runs (preserve authenticated read)
-- ───────────────────────────────────────────────────────────────────────────
ALTER TABLE public.scheduler_runs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Allow anon read scheduler_runs" ON public.scheduler_runs;
DROP POLICY IF EXISTS "Allow anon insert scheduler_runs" ON public.scheduler_runs;
DROP POLICY IF EXISTS "Allow anon update scheduler_runs" ON public.scheduler_runs;
DROP POLICY IF EXISTS "Allow authenticated users to read scheduler_runs" ON public.scheduler_runs;
DROP POLICY IF EXISTS "Allow service write scheduler_runs" ON public.scheduler_runs;
DROP POLICY IF EXISTS "Allow service role full access on scheduler_runs" ON public.scheduler_runs;

CREATE POLICY "Allow authenticated users to read scheduler_runs"
  ON public.scheduler_runs
  FOR SELECT
  TO authenticated
  USING (true);

CREATE POLICY "Allow service role full access on scheduler_runs"
  ON public.scheduler_runs
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 3. Missing table: public.email_verifications (custom OTP auth)
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.email_verifications (
  email        text        PRIMARY KEY,
  otp_hash     text        NOT NULL,
  expires_at   timestamptz NOT NULL,
  attempts     integer     NOT NULL DEFAULT 0,
  resend_count integer     NOT NULL DEFAULT 1,
  verified     boolean     NOT NULL DEFAULT false,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.email_verifications ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on email_verifications" ON public.email_verifications;
CREATE POLICY "Service role full access on email_verifications"
  ON public.email_verifications
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 4. Missing table: public.subscriptions (+ razorpay_payment_id column)
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.subscriptions (
  user_id             uuid        PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
  plan                text        NOT NULL DEFAULT 'free',
  status              text        NOT NULL DEFAULT 'active',
  starts_at           timestamptz NOT NULL DEFAULT now(),
  expires_at          timestamptz,
  razorpay_payment_id text,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.subscriptions
  ADD COLUMN IF NOT EXISTS razorpay_payment_id text;

CREATE INDEX IF NOT EXISTS idx_subscriptions_plan
  ON public.subscriptions (plan);

ALTER TABLE public.subscriptions ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Allow users to read their own subscription" ON public.subscriptions;
DROP POLICY IF EXISTS "Service role full access on subscriptions" ON public.subscriptions;

CREATE POLICY "Allow users to read their own subscription"
  ON public.subscriptions
  FOR SELECT
  TO authenticated
  USING (auth.uid() = user_id);

CREATE POLICY "Service role full access on subscriptions"
  ON public.subscriptions
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 5. Missing table: public.usage_tracking (monthly analytics)
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.usage_tracking (
  user_id            uuid        NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  month              text        NOT NULL,
  ai_generations     integer     NOT NULL DEFAULT 0,
  csv_exports        integer     NOT NULL DEFAULT 0,
  leads_viewed       integer     NOT NULL DEFAULT 0,
  notifications_sent integer     NOT NULL DEFAULT 0,
  updated_at         timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, month)
);

ALTER TABLE public.usage_tracking ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Allow users to read their own usage" ON public.usage_tracking;
DROP POLICY IF EXISTS "Service role full access on usage_tracking" ON public.usage_tracking;

CREATE POLICY "Allow users to read their own usage"
  ON public.usage_tracking
  FOR SELECT
  TO authenticated
  USING (auth.uid() = user_id);

CREATE POLICY "Service role full access on usage_tracking"
  ON public.usage_tracking
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 6. Missing table: public.daily_usage (daily limit enforcement)
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.daily_usage (
  user_id        uuid        NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  date           date        NOT NULL DEFAULT current_date,
  ai_generations integer     NOT NULL DEFAULT 0,
  csv_exports    integer     NOT NULL DEFAULT 0,
  updated_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, date)
);

ALTER TABLE public.daily_usage ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Allow users to read their own daily usage" ON public.daily_usage;
DROP POLICY IF EXISTS "Service role full access on daily_usage" ON public.daily_usage;

CREATE POLICY "Allow users to read their own daily usage"
  ON public.daily_usage
  FOR SELECT
  TO authenticated
  USING (auth.uid() = user_id);

CREATE POLICY "Service role full access on daily_usage"
  ON public.daily_usage
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

COMMIT;
