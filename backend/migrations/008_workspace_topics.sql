-- ===========================================================================
-- 008_workspace_topics.sql
-- SignalRadar 2.0 — Dynamic Per-User / Multi-Topic Tracking
-- ===========================================================================
-- Safe, idempotent, additive migration.
--   * Lets every workspace/user track multiple niches simultaneously, pause
--     or switch topics day-to-day, and run targeted scans without editing .env.
--   * RLS enforces members-only read for `authenticated`, full access for
--     `service_role`, and default-deny for `anon`.
-- ===========================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS public.project_topics (
  id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id    text        NOT NULL REFERENCES public.workspaces(id) ON DELETE CASCADE,
  project_id      text        NOT NULL,
  query           text        NOT NULL,
  se_site         text        NOT NULL DEFAULT 'pm',
  hn_tags         text        NOT NULL DEFAULT 'story',
  exact_phrase    boolean     NOT NULL DEFAULT true,
  target_segment  text,
  target_question text,
  fetch_limit     integer     NOT NULL DEFAULT 5 CHECK (fetch_limit BETWEEN 1 AND 20),
  score_limit     integer     NOT NULL DEFAULT 6 CHECK (score_limit BETWEEN 0 AND 20),
  enabled         boolean     NOT NULL DEFAULT true,
  last_scanned_at timestamptz,
  last_status     text        NOT NULL DEFAULT 'never',
  last_error      text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, project_id)
);

CREATE INDEX IF NOT EXISTS idx_project_topics_ws_enabled
  ON public.project_topics (workspace_id, enabled);

-- Seed the demo topic so existing synthetic-demo data continues smoothly
INSERT INTO public.project_topics (
  workspace_id,
  project_id,
  query,
  se_site,
  hn_tags,
  exact_phrase,
  target_segment,
  target_question,
  enabled
)
VALUES (
  'synthetic-demo',
  'design-approvals',
  'client approval',
  'pm',
  'story',
  true,
  'Independent founders and small product/design teams',
  'What recurring workflow bottlenecks, tool gaps, or active buying needs exist around client approvals and project coordination?',
  true
)
ON CONFLICT (workspace_id, project_id) DO NOTHING;

ALTER TABLE public.project_topics ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Members can view workspace topics" ON public.project_topics;
DROP POLICY IF EXISTS "Service role full access on project_topics" ON public.project_topics;

CREATE POLICY "Members can view workspace topics"
  ON public.project_topics
  FOR SELECT
  TO authenticated
  USING (
    EXISTS (
      SELECT 1 FROM public.memberships m
      WHERE m.workspace_id = project_topics.workspace_id
        AND m.user_id = auth.uid()
    )
  );

CREATE POLICY "Service role full access on project_topics"
  ON public.project_topics
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

COMMIT;
