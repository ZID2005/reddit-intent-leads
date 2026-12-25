-- ===========================================================================
-- 005_workspaces_and_rls.sql
-- SignalRadar 2.0 — Phase 5: Workspaces, Memberships & Isolation Policies
-- ===========================================================================
-- Safe, idempotent, additive migration.
--   * Does NOT delete or alter existing `posts` (997 rows), `scheduler_runs`,
--     or `synthetic-demo` rows.
--   * Adds:
--       1. public.workspaces   (workspace registry with optional owner_user_id)
--       2. public.memberships  (per-user role-based workspace membership)
--   * Seeds the `synthetic-demo` workspace record idempotently.
--   * RLS enforces that `authenticated` users can ONLY read their own
--     memberships and workspaces they belong to; `service_role` has full access.
-- ===========================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS public.workspaces (
  id            text        PRIMARY KEY,
  name          text        NOT NULL,
  owner_user_id uuid        REFERENCES auth.users(id) ON DELETE SET NULL,
  created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.memberships (
  workspace_id text        NOT NULL REFERENCES public.workspaces(id) ON DELETE CASCADE,
  user_id      uuid        NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  role         text        NOT NULL DEFAULT 'viewer' CHECK (role IN ('owner', 'editor', 'viewer')),
  created_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (workspace_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_memberships_user
  ON public.memberships (user_id);

-- Seed synthetic demo workspace (no owner; managed via backend service_role)
INSERT INTO public.workspaces (id, name, owner_user_id)
VALUES ('synthetic-demo', 'Synthetic Demo Workspace', NULL)
ON CONFLICT (id) DO NOTHING;

-- Enable RLS
ALTER TABLE public.workspaces ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memberships ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Members can view their workspaces" ON public.workspaces;
DROP POLICY IF EXISTS "Service role full access on workspaces" ON public.workspaces;

CREATE POLICY "Members can view their workspaces"
  ON public.workspaces
  FOR SELECT
  TO authenticated
  USING (
    EXISTS (
      SELECT 1 FROM public.memberships m
      WHERE m.workspace_id = workspaces.id
        AND m.user_id = auth.uid()
    )
  );

CREATE POLICY "Service role full access on workspaces"
  ON public.workspaces
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

DROP POLICY IF EXISTS "Users can view their own memberships" ON public.memberships;
DROP POLICY IF EXISTS "Service role full access on memberships" ON public.memberships;

CREATE POLICY "Users can view their own memberships"
  ON public.memberships
  FOR SELECT
  TO authenticated
  USING (auth.uid() = user_id);

CREATE POLICY "Service role full access on memberships"
  ON public.memberships
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

COMMIT;
