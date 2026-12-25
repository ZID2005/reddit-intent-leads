-- ===========================================================================
-- 003_problem_clusters.sql
-- SignalRadar 2.0 — Phase 3: Problem Clusters & Opportunity Cards
-- ===========================================================================
-- Safe, idempotent, additive migration.
--   * Does NOT modify `posts`, `scheduler_runs`, `source_observations`,
--     `analysis_runs`, `signal_scores`, or `evidence_refs`.
--   * Adds:
--       1. public.problem_clusters (opportunity cards, independent vs duplicate
--                                   counts, source breakdown, unknowns, history)
--       2. public.cluster_members  (cluster <-> observation mapping supporting
--                                   human merge/split operations)
--   * RLS enabled with default-deny for `anon` and `authenticated` until
--     Phase 5 workspace auth lands; `service_role` has full backend access.
-- ===========================================================================

BEGIN;

-- ───────────────────────────────────────────────────────────────────────────
-- 1. Table: public.problem_clusters
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.problem_clusters (
  id                     uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id           text        NOT NULL DEFAULT 'default',
  project_id             text        NOT NULL DEFAULT 'default',
  cluster_key            text        NOT NULL,
  issue_statement        text        NOT NULL,
  affected_segment       text,
  independent_count      integer     NOT NULL DEFAULT 0 CHECK (independent_count >= 0),
  duplicate_count        integer     NOT NULL DEFAULT 0 CHECK (duplicate_count >= 0),
  counterevidence_count  integer     NOT NULL DEFAULT 0 CHECK (counterevidence_count >= 0),
  source_breakdown       jsonb       NOT NULL DEFAULT '{}'::jsonb,
  mentioned_alternatives jsonb       NOT NULL DEFAULT '[]'::jsonb,
  avg_relevance          integer     CHECK (avg_relevance IS NULL OR avg_relevance BETWEEN 0 AND 100),
  avg_pain_severity      integer     CHECK (avg_pain_severity IS NULL OR avg_pain_severity BETWEEN 0 AND 100),
  avg_urgency            integer     CHECK (avg_urgency IS NULL OR avg_urgency BETWEEN 0 AND 100),
  avg_purchase_intent    integer     CHECK (avg_purchase_intent IS NULL OR avg_purchase_intent BETWEEN 0 AND 100),
  evidence_strength      text        NOT NULL DEFAULT 'weak' CHECK (
    evidence_strength IN ('weak', 'moderate', 'strong')
  ),
  evidence_disclosure    text        NOT NULL DEFAULT '',
  open_assumptions       jsonb       NOT NULL DEFAULT '[]'::jsonb,
  freshness_status       text        NOT NULL DEFAULT 'fresh' CHECK (
    freshness_status IN ('fresh', 'stale')
  ),
  is_saved               boolean     NOT NULL DEFAULT false,
  latest_observation_at  timestamptz,
  history                jsonb       NOT NULL DEFAULT '[]'::jsonb,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, project_id, cluster_key)
);

CREATE INDEX IF NOT EXISTS idx_problem_clusters_workspace_project
  ON public.problem_clusters (workspace_id, project_id, updated_at DESC);

ALTER TABLE public.problem_clusters ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on problem_clusters" ON public.problem_clusters;
CREATE POLICY "Service role full access on problem_clusters"
  ON public.problem_clusters
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 2. Table: public.cluster_members
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.cluster_members (
  cluster_id           uuid        NOT NULL REFERENCES public.problem_clusters(id) ON DELETE CASCADE,
  observation_id       uuid        NOT NULL REFERENCES public.source_observations(id) ON DELETE CASCADE,
  workspace_id         text        NOT NULL DEFAULT 'default',
  membership_source    text        NOT NULL DEFAULT 'auto' CHECK (
    membership_source IN ('auto', 'manual_merge', 'manual_split')
  ),
  is_duplicate_content boolean     NOT NULL DEFAULT false,
  is_counterevidence   boolean     NOT NULL DEFAULT false,
  added_at             timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (cluster_id, observation_id)
);

CREATE INDEX IF NOT EXISTS idx_cluster_members_observation
  ON public.cluster_members (observation_id);

ALTER TABLE public.cluster_members ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on cluster_members" ON public.cluster_members;
CREATE POLICY "Service role full access on cluster_members"
  ON public.cluster_members
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

COMMIT;
