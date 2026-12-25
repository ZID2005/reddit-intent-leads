-- ===========================================================================
-- 001_source_observations.sql
-- SignalRadar 2.0 — Phase 1: Canonical Source Schema & Retryable Ingestion
-- ===========================================================================
-- Safe, idempotent, additive migration.
--   * Does NOT modify or touch existing `posts` (997 rows) or `scheduler_runs`.
--   * Adds:
--       1. public.source_connections  (cursor, policy status, rate-limit backoff)
--       2. public.source_observations (canonical inbox, fingerprint dedupe,
--                                      separated classification/retry state)
--   * RLS is enabled with default-deny for `anon` and `authenticated` until
--     workspace/membership authorization lands in Phase 5; `service_role` has
--     full backend access.
-- ===========================================================================

BEGIN;

-- ───────────────────────────────────────────────────────────────────────────
-- 1. Table: public.source_connections
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.source_connections (
  id                   uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id         text        NOT NULL DEFAULT 'default',
  project_id           text        NOT NULL DEFAULT 'default',
  source_type          text        NOT NULL CHECK (
    source_type IN (
      'synthetic', 'csv_import', 'json_import',
      'interview', 'survey', 'support',
      'reddit', 'x', 'linkedin'
    )
  ),
  connection_name      text        NOT NULL,
  enabled              boolean     NOT NULL DEFAULT false,
  permission_status    text        NOT NULL DEFAULT 'unconfirmed' CHECK (
    permission_status IN (
      'synthetic', 'consented', 'approved', 'unconfirmed', 'blocked'
    )
  ),
  cursor               text,
  last_successful_run_at timestamptz,
  last_status          text        NOT NULL DEFAULT 'never_run' CHECK (
    last_status IN (
      'never_run', 'ok', 'rate_limited', 'timeout', 'blocked', 'error', 'stale'
    )
  ),
  last_error           text,
  rate_limit_remaining integer,
  backoff_until        timestamptz,
  updated_at           timestamptz NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, project_id, source_type, connection_name)
);

CREATE INDEX IF NOT EXISTS idx_source_connections_lookup
  ON public.source_connections (workspace_id, project_id, source_type);

ALTER TABLE public.source_connections ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on source_connections" ON public.source_connections;
CREATE POLICY "Service role full access on source_connections"
  ON public.source_connections
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 2. Table: public.source_observations
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.source_observations (
  id                    uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id          text        NOT NULL DEFAULT 'default',
  project_id            text        NOT NULL DEFAULT 'default',
  source_type           text        NOT NULL CHECK (
    source_type IN (
      'synthetic', 'csv_import', 'json_import',
      'interview', 'survey', 'support',
      'reddit', 'x', 'linkedin'
    )
  ),
  external_id           text        NOT NULL,
  source_url_or_ref     text,
  title                 text,
  body                  text        NOT NULL,
  language              text        NOT NULL DEFAULT 'en',
  published_at          timestamptz,
  retrieved_at          timestamptz NOT NULL DEFAULT now(),
  content_fingerprint   text        NOT NULL,
  is_duplicate_content  boolean     NOT NULL DEFAULT false,
  duplicate_of_id       uuid        REFERENCES public.source_observations(id) ON DELETE SET NULL,
  retention_policy      text        NOT NULL DEFAULT 'standard_90d',
  expires_at            timestamptz,
  access_scope          text        NOT NULL DEFAULT 'workspace' CHECK (
    access_scope IN ('public_authorized', 'workspace', 'private_import')
  ),
  classification_status text        NOT NULL DEFAULT 'queued' CHECK (
    classification_status IN (
      'queued', 'processing', 'scored',
      'failed_retryable', 'failed_terminal', 'reviewed'
    )
  ),
  attempt_count         integer     NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
  next_retry_at         timestamptz,
  last_error            text,
  raw_metadata          jsonb       NOT NULL DEFAULT '{}'::jsonb,
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, source_type, external_id)
);

-- Fast queue polling for Phase 2 classifier jobs
CREATE INDEX IF NOT EXISTS idx_source_obs_queue
  ON public.source_observations (workspace_id, classification_status, next_retry_at);

-- Fast near-copy / duplicate-content lookup
CREATE INDEX IF NOT EXISTS idx_source_obs_fingerprint
  ON public.source_observations (workspace_id, content_fingerprint);

-- Fast recency filtering per project
CREATE INDEX IF NOT EXISTS idx_source_obs_project_published
  ON public.source_observations (project_id, published_at DESC);

-- Fast expiry cleanup / retention propagation
CREATE INDEX IF NOT EXISTS idx_source_obs_expires_at
  ON public.source_observations (expires_at)
  WHERE expires_at IS NOT NULL;

ALTER TABLE public.source_observations ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on source_observations" ON public.source_observations;
CREATE POLICY "Service role full access on source_observations"
  ON public.source_observations
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

COMMIT;
