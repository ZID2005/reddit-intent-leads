-- ===========================================================================
-- 007_add_stack_exchange_source.sql
-- SignalRadar 2.0 — Phase 7: Zero-Cost Live Source (Stack Exchange API)
-- ===========================================================================
-- Safe, idempotent, additive migration.
--   * Extends `source_type` CHECK constraints on `source_connections` and
--     `source_observations` to allow `'stack_exchange'`.
--   * Does NOT delete, truncate, or modify any existing rows.
-- ===========================================================================

BEGIN;

DO $$
DECLARE
  c_name text;
BEGIN
  FOR c_name IN
    SELECT con.conname
    FROM pg_constraint con
    JOIN pg_class rel ON rel.oid = con.conrelid
    JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
    WHERE nsp.nspname = 'public'
      AND rel.relname = 'source_connections'
      AND con.contype = 'c'
      AND pg_get_constraintdef(con.oid) LIKE '%source_type%'
  LOOP
    EXECUTE format('ALTER TABLE public.source_connections DROP CONSTRAINT %I', c_name);
  END LOOP;

  FOR c_name IN
    SELECT con.conname
    FROM pg_constraint con
    JOIN pg_class rel ON rel.oid = con.conrelid
    JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
    WHERE nsp.nspname = 'public'
      AND rel.relname = 'source_observations'
      AND con.contype = 'c'
      AND pg_get_constraintdef(con.oid) LIKE '%source_type%'
  LOOP
    EXECUTE format('ALTER TABLE public.source_observations DROP CONSTRAINT %I', c_name);
  END LOOP;
END $$;

ALTER TABLE public.source_connections
  ADD CONSTRAINT source_connections_source_type_check CHECK (
    source_type IN (
      'synthetic', 'csv_import', 'json_import',
      'interview', 'survey', 'support',
      'hacker_news', 'stack_exchange', 'reddit', 'x', 'linkedin'
    )
  );

ALTER TABLE public.source_observations
  ADD CONSTRAINT source_observations_source_type_check CHECK (
    source_type IN (
      'synthetic', 'csv_import', 'json_import',
      'interview', 'survey', 'support',
      'hacker_news', 'stack_exchange', 'reddit', 'x', 'linkedin'
    )
  );

COMMIT;
