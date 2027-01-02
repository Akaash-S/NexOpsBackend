-- NexOps Restricted Application Database Role & Least-Privilege Grants
-- =====================================================================
-- Run as the table-owner role (e.g., neondb_owner in Neon, nexops_owner/postgres in CI/local)
-- AFTER running `alembic upgrade head`.
--
-- Replace <APP_ROLE_PASSWORD> with a strong random password ONLY when creating
-- the role for the first time (never commit real passwords).
-- If `nexops_app_role` already exists, its password and attributes are NOT modified,
-- and this script fails loudly if it has SUPERUSER or BYPASSRLS.

DO $$
DECLARE
    v_super boolean;
    v_bypass boolean;
BEGIN
    SELECT rolsuper, rolbypassrls
      INTO v_super, v_bypass
      FROM pg_roles
     WHERE rolname = 'nexops_app_role';

    IF NOT FOUND THEN
        CREATE ROLE nexops_app_role
            WITH LOGIN PASSWORD '<APP_ROLE_PASSWORD>'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
    ELSE
        IF v_super OR v_bypass THEN
            RAISE EXCEPTION
                'Refusing to configure nexops_app_role: existing role has elevated privileges (rolsuper=%, rolbypassrls=%)',
                v_super, v_bypass;
        END IF;
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO nexops_app_role;

-- Revoke any prior grants across all existing tables/sequences (including backups/extras)
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM nexops_app_role;
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM nexops_app_role;

-- Named list of tenant/application tables (SELECT, INSERT, UPDATE, DELETE only — NO TRUNCATE)
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
    public.alerts,
    public.candidate_causes,
    public.dependencies,
    public.deployments,
    public.events,
    public.incidents,
    public.postmortems,
    public.repos,
    public.scoring_weight_recalibrations,
    public.users,
    public.workspace_acknowledgments,
    public.workspaces
TO nexops_app_role;

-- Append-only feedback ledger: SELECT, INSERT only (no UPDATE, DELETE, TRUNCATE)
GRANT SELECT, INSERT ON TABLE public.candidate_cause_feedback_logs TO nexops_app_role;

-- Migration metadata: read-only SELECT only
GRANT SELECT ON TABLE public.alembic_version TO nexops_app_role;

-- Sequences: USAGE, SELECT only
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO nexops_app_role;

-- Do not auto-grant privileges on future tables/backups created by the owner
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    REVOKE ALL ON TABLES FROM nexops_app_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO nexops_app_role;
