-- NexOps Restricted Application Database Role & Least-Privilege Grants
-- =====================================================================
-- Run as the table-owner role (e.g., neondb_owner in Neon, postgres in CI/local)
-- AFTER running `alembic upgrade head`.
--
-- Replace placeholders before running:
--   <APP_ROLE_PASSWORD>  -> strong random password (never commit real passwords)
--   current_user         -> automatically binds DEFAULT PRIVILEGES to the owner running this script

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexops_app_role') THEN
        CREATE ROLE nexops_app_role
            WITH LOGIN PASSWORD '<APP_ROLE_PASSWORD>'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
    ELSE
        ALTER ROLE nexops_app_role
            WITH LOGIN PASSWORD '<APP_ROLE_PASSWORD>'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO nexops_app_role;

-- Reset all table grants, then grant least-privilege CRUD
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM nexops_app_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO nexops_app_role;

-- Append-only ledger: no UPDATE or DELETE on candidate_cause_feedback_logs
REVOKE UPDATE, DELETE ON TABLE public.candidate_cause_feedback_logs FROM nexops_app_role;

-- Migration metadata: read-only SELECT on alembic_version
REVOKE ALL PRIVILEGES ON TABLE public.alembic_version FROM nexops_app_role;
GRANT SELECT ON TABLE public.alembic_version TO nexops_app_role;

-- Sequences: USAGE, SELECT only
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM nexops_app_role;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO nexops_app_role;

-- Future tables & sequences created by the owner running this script
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    REVOKE ALL ON TABLES FROM nexops_app_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO nexops_app_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO nexops_app_role;
