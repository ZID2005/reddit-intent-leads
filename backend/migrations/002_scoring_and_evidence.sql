-- ===========================================================================
-- 002_scoring_and_evidence.sql
-- SignalRadar 2.0 — Phase 2: Versioned Scoring & Grounded Evidence Refs
-- ===========================================================================
-- Safe, idempotent, additive migration.
--   * Does NOT modify `posts` (997 rows), `scheduler_runs`, or existing
--     `source_observations` rows.
--   * Adds:
--       1. public.analysis_runs  (model/prompt version, tokens, budget, outcomes)
--       2. public.signal_scores  (versioned multi-dimension scores, nullable!)
--       3. public.evidence_refs  (verbatim quotes grounded to source text)
--   * RLS enabled with default-deny for `anon` and `authenticated` until
--     Phase 5 workspace auth lands; `service_role` has full backend access.
-- ===========================================================================

BEGIN;

-- ───────────────────────────────────────────────────────────────────────────
-- 1. Table: public.analysis_runs
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.analysis_runs (
  id                       uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id             text        NOT NULL DEFAULT 'default',
  project_id               text        NOT NULL DEFAULT 'default',
  model_name               text        NOT NULL,
  prompt_version           text        NOT NULL,
  target_segment           text        NOT NULL,
  target_question          text        NOT NULL,
  status                   text        NOT NULL DEFAULT 'running' CHECK (
    status IN ('running', 'completed', 'partial', 'budget_stopped', 'failed')
  ),
  claimed_count            integer     NOT NULL DEFAULT 0 CHECK (claimed_count >= 0),
  scored_count             integer     NOT NULL DEFAULT 0 CHECK (scored_count >= 0),
  failed_retryable_count   integer     NOT NULL DEFAULT 0 CHECK (failed_retryable_count >= 0),
  failed_terminal_count    integer     NOT NULL DEFAULT 0 CHECK (failed_terminal_count >= 0),
  ungrounded_spans_dropped integer     NOT NULL DEFAULT 0 CHECK (ungrounded_spans_dropped >= 0),
  prompt_tokens            integer     NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
  completion_tokens        integer     NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
  error_summary            text,
  started_at               timestamptz NOT NULL DEFAULT now(),
  completed_at             timestamptz
);

CREATE INDEX IF NOT EXISTS idx_analysis_runs_workspace_started
  ON public.analysis_runs (workspace_id, started_at DESC);

ALTER TABLE public.analysis_runs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on analysis_runs" ON public.analysis_runs;
CREATE POLICY "Service role full access on analysis_runs"
  ON public.analysis_runs
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 2. Table: public.signal_scores (versioned, never mutates prior versions)
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.signal_scores (
  id                     uuid             PRIMARY KEY DEFAULT gen_random_uuid(),
  observation_id         uuid             NOT NULL REFERENCES public.source_observations(id) ON DELETE CASCADE,
  analysis_run_id        uuid             REFERENCES public.analysis_runs(id) ON DELETE SET NULL,
  workspace_id           text             NOT NULL DEFAULT 'default',
  model_name             text             NOT NULL,
  prompt_version         text             NOT NULL,
  primary_category       text             NOT NULL CHECK (
    primary_category IN (
      'buying_intent', 'pain_point', 'comparison', 'competitor_gap',
      'counterexample', 'research', 'discussion', 'unknown'
    )
  ),
  relevance_score        integer          CHECK (relevance_score IS NULL OR relevance_score BETWEEN 0 AND 100),
  pain_severity_score    integer          CHECK (pain_severity_score IS NULL OR pain_severity_score BETWEEN 0 AND 100),
  urgency_score          integer          CHECK (urgency_score IS NULL OR urgency_score BETWEEN 0 AND 100),
  purchase_intent_score  integer          CHECK (purchase_intent_score IS NULL OR purchase_intent_score BETWEEN 0 AND 100),
  evidence_quality       text             NOT NULL CHECK (evidence_quality IN ('low', 'medium', 'high')),
  confidence             double precision NOT NULL CHECK (confidence BETWEEN 0.0 AND 1.0),
  is_counterevidence     boolean          NOT NULL DEFAULT false,
  mentioned_alternatives jsonb            NOT NULL DEFAULT '[]'::jsonb,
  rationale              text             NOT NULL,
  uncertainty_notes      text,
  ungrounded_count       integer          NOT NULL DEFAULT 0 CHECK (ungrounded_count >= 0),
  created_at             timestamptz      NOT NULL DEFAULT now(),
  UNIQUE (observation_id, model_name, prompt_version)
);

CREATE INDEX IF NOT EXISTS idx_signal_scores_observation
  ON public.signal_scores (observation_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_signal_scores_workspace_category
  ON public.signal_scores (workspace_id, primary_category);

ALTER TABLE public.signal_scores ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on signal_scores" ON public.signal_scores;
CREATE POLICY "Service role full access on signal_scores"
  ON public.signal_scores
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- ───────────────────────────────────────────────────────────────────────────
-- 3. Table: public.evidence_refs (verbatim grounded supporting spans)
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.evidence_refs (
  id                 uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  signal_score_id    uuid        NOT NULL REFERENCES public.signal_scores(id) ON DELETE CASCADE,
  observation_id     uuid        NOT NULL REFERENCES public.source_observations(id) ON DELETE CASCADE,
  workspace_id       text        NOT NULL DEFAULT 'default',
  dimension          text        NOT NULL CHECK (
    dimension IN (
      'relevance', 'pain_severity', 'urgency',
      'purchase_intent', 'counterevidence', 'alternative'
    )
  ),
  quote_text         text        NOT NULL,
  char_start         integer     CHECK (char_start IS NULL OR char_start >= 0),
  char_end           integer     CHECK (char_end IS NULL OR char_end >= 0),
  verified_substring boolean     NOT NULL DEFAULT false,
  created_at         timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_evidence_refs_score
  ON public.evidence_refs (signal_score_id);

CREATE INDEX IF NOT EXISTS idx_evidence_refs_observation
  ON public.evidence_refs (observation_id);

ALTER TABLE public.evidence_refs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Service role full access on evidence_refs" ON public.evidence_refs;
CREATE POLICY "Service role full access on evidence_refs"
  ON public.evidence_refs
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

COMMIT;
