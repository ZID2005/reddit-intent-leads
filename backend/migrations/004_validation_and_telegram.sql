-- ===========================================================================
-- 004_validation_and_telegram.sql
-- SignalRadar 2.0 — Phase 4: Validation Workspace & Opt-in Telegram Alerts
-- ===========================================================================
-- Safe, idempotent, additive migration.
--   * Does NOT modify any existing tables or rows.
--   * Adds:
--       1. public.validation_tests         (hypotheses, experiments, go/no-go log)
--       2. public.user_feedback            (save/dismiss/relevance feedback)
--       3. public.notification_preferences (opt-in Telegram prefs, hashed link code)
--       4. public.notification_outbox      (per-user/per-signal dedupe, retries, audit)
--   * RLS enabled with default-deny for `anon` and `authenticated` until
--     Phase 5 JWT + workspace isolation lands; `service_role` full access.
-- ===========================================================================

BEGIN;

-- ───────────────────────────────────────────────────────────────────────────
-- 1. Table: public.validation_tests
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.validation_tests (
  id                uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id      text        NOT NULL DEFAULT 'default',
  project_id        text        NOT NULL DEFAULT 'default',
  cluster_id        uuid        REFERENCES public.problem_clusters(id) ON DELETE SET NULL,
  hypothesis        text        NOT NULL,
  test_type         text        NOT NULL DEFAULT 'interview' CHECK (
    test_type IN ('interview', 'landing_page', 'concierge', 'pilot', 'pricing_test', 'survey')
  ),
  interview_notes   text        NOT NULL DEFAULT '',
  buyer_commitment  text        NOT NULL DEFAULT 'none' CHECK (
    buyer_commitment IN ('none', 'interest', 'meeting_booked', 'letter_of_intent', 'paid_pilot')
  ),
  next_test         text,
  confidence        text        NOT NULL DEFAULT 'low' CHECK (
    confidence IN ('low', 'medium', 'high')
  ),
  decision          text        NOT NULL DEFAULT 'exploring' CHECK (
    decision IN ('exploring', 'go', 'iterate', 'no_go', 'parked')
  ),
  decision_history  jsonb       NOT NULL DEFAULT '[]'::jsonb,
  consent_confirmed boolean     NOT NULL DEFAULT true,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_validation_tests_workspace_project
  ON public.validation_tests (workspace_id, project_id, updated_at DESC);

ALTER TABLE public.validation_tests ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on validation_tests" ON public.validation_tests;
CREATE POLICY "Service role full access on validation_tests"
  ON public.validation_tests
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 2. Table: public.user_feedback
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.user_feedback (
  id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id    text        NOT NULL DEFAULT 'default',
  user_id         text        NOT NULL,
  target_type     text        NOT NULL CHECK (target_type IN ('observation', 'cluster', 'alert')),
  target_id       text        NOT NULL,
  action          text        NOT NULL CHECK (
    action IN ('save', 'dismiss', 'helpful', 'not_relevant', 'duplicate')
  ),
  note            text,
  idempotency_key text,
  created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_user_feedback_idempotency
  ON public.user_feedback (idempotency_key)
  WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_user_feedback_target
  ON public.user_feedback (workspace_id, target_type, target_id);

ALTER TABLE public.user_feedback ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on user_feedback" ON public.user_feedback;
CREATE POLICY "Service role full access on user_feedback"
  ON public.user_feedback
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 3. Table: public.notification_preferences
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.notification_preferences (
  user_id              text        PRIMARY KEY,
  workspace_id         text        NOT NULL DEFAULT 'default',
  enabled              boolean     NOT NULL DEFAULT false,
  paused               boolean     NOT NULL DEFAULT false,
  opt_in_categories    jsonb       NOT NULL DEFAULT '["buying_intent","pain_point"]'::jsonb,
  min_relevance        integer     NOT NULL DEFAULT 60 CHECK (min_relevance BETWEEN 0 AND 100),
  min_purchase_intent  integer     NOT NULL DEFAULT 50 CHECK (min_purchase_intent BETWEEN 0 AND 100),
  frequency            text        NOT NULL DEFAULT 'daily' CHECK (
    frequency IN ('instant', 'daily', 'weekly')
  ),
  timezone             text        NOT NULL DEFAULT 'UTC',
  quiet_hours_start    integer     CHECK (quiet_hours_start IS NULL OR quiet_hours_start BETWEEN 0 AND 23),
  quiet_hours_end      integer     CHECK (quiet_hours_end IS NULL OR quiet_hours_end BETWEEN 0 AND 23),
  telegram_chat_id     text,
  link_code_hash       text,
  link_code_expires_at timestamptz,
  linked_at            timestamptz,
  updated_at           timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.notification_preferences ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on notification_preferences" ON public.notification_preferences;
CREATE POLICY "Service role full access on notification_preferences"
  ON public.notification_preferences
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 4. Table: public.notification_outbox (per-user/per-signal dedupe + retries)
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.notification_outbox (
  id                   uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id         text        NOT NULL DEFAULT 'default',
  user_id              text        NOT NULL,
  channel              text        NOT NULL DEFAULT 'telegram' CHECK (channel IN ('telegram')),
  signal_key           text        NOT NULL,
  target_type          text        NOT NULL DEFAULT 'cluster' CHECK (target_type IN ('cluster', 'observation', 'digest')),
  target_id            text        NOT NULL,
  summary_text         text        NOT NULL,
  dashboard_url        text,
  digest_batch_id      text,
  status               text        NOT NULL DEFAULT 'pending' CHECK (
    status IN ('pending', 'sent', 'skipped_quiet_hours', 'skipped_paused', 'failed_retryable', 'failed_terminal')
  ),
  attempt_count        integer     NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
  next_retry_at        timestamptz,
  provider_message_id  text,
  last_error           text,
  delivered_at         timestamptz,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  UNIQUE (user_id, signal_key)
);

CREATE INDEX IF NOT EXISTS idx_notification_outbox_status
  ON public.notification_outbox (status, next_retry_at);

ALTER TABLE public.notification_outbox ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on notification_outbox" ON public.notification_outbox;
CREATE POLICY "Service role full access on notification_outbox"
  ON public.notification_outbox
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

COMMIT;
