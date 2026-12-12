-- Migration: 026_privileges.sql
-- Purpose: Provision Bursar's private runtime owners and caller roles.
-- Depends on: All Bursar tables and sequences defined through 025.
-- Security: Close schema access and enable RLS before granting runtime capabilities.
--   Validate existing cluster-wide roles even on a fresh database.

REVOKE ALL ON SCHEMA bursar FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA bursar FROM PUBLIC;

-- The runner commits the entire baseline together. Migration 029 revokes the
-- PUBLIC table and function defaults after the last views and RPCs are defined.
DO $$
DECLARE
    v_table regclass;
BEGIN
    FOR v_table IN
        SELECT oid::regclass
        FROM pg_class
        WHERE relnamespace = 'bursar'::regnamespace AND relkind IN ('r', 'p')
    LOOP
        EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', v_table);
    END LOOP;
END
$$;

-- Only the migration principal may assume an owner role. Host logins can
-- have SET-only access to one caller role (client or operator).
DO $$
DECLARE
    v_owners constant name[] := ARRAY['bursar_runtime', 'bursar_operator_runtime', 'bursar_partition_runtime'];
    v_role name;
BEGIN
    FOREACH v_role IN ARRAY v_owners || ARRAY['bursar_client', 'bursar_operator']::name[]
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
            EXECUTE format(
                'CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
                'NOINHERIT NOREPLICATION NOBYPASSRLS',
                v_role
            );
        END IF;

        IF EXISTS (
            SELECT 1
            FROM pg_roles
            WHERE rolname = v_role
              AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                   OR rolinherit OR rolreplication OR rolbypassrls)
        ) THEN
            RAISE EXCEPTION '% has unsafe attributes', v_role
                USING ERRCODE = '55000';
        END IF;

        IF EXISTS (SELECT 1 FROM pg_auth_members WHERE member = v_role::regrole) THEN
            RAISE EXCEPTION '% must not be a member of another role', v_role
                USING ERRCODE = '55000';
        END IF;

        EXECUTE format(
            'GRANT %I TO %I WITH ADMIN FALSE, INHERIT FALSE, SET TRUE',
            v_role, current_user
        );

        -- A non-superuser creator also holds PostgreSQL's separate ADMIN
        -- grant. Verify the explicit SET grant without relying on that row.
        IF NOT EXISTS (
            SELECT 1 FROM pg_auth_members
            WHERE roleid = v_role::regrole
              AND member = current_user::regrole
              AND NOT admin_option AND NOT inherit_option AND set_option
        ) THEN
            RAISE EXCEPTION 'unsafe % membership options', v_role
                USING ERRCODE = '55000';
        END IF;

        IF v_role = ANY(v_owners) THEN
            IF EXISTS (
                SELECT 1 FROM pg_auth_members
                WHERE roleid = v_role::regrole AND member <> current_user::regrole
            ) THEN
                RAISE EXCEPTION '% has an unauthorized member', v_role
                    USING ERRCODE = '55000';
            END IF;

            -- SET-only membership requires changing defaults as each owner.
            -- A schema-scoped REVOKE cannot remove the global PUBLIC default.
            EXECUTE format('SET LOCAL ROLE %I', v_role);
            ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
            RESET ROLE;
        END IF;
    END LOOP;

    IF EXISTS (
        SELECT 1
        FROM pg_auth_members AS membership
        JOIN pg_roles AS principal ON principal.oid = membership.member
        WHERE membership.roleid IN ('bursar_client'::regrole, 'bursar_operator'::regrole)
          AND membership.member <> current_user::regrole
          AND (
              NOT principal.rolcanlogin
              OR principal.rolsuper
              OR principal.rolcreatedb
              OR principal.rolcreaterole
              OR principal.rolreplication
              OR principal.rolbypassrls
              OR membership.admin_option
              OR membership.inherit_option
              OR NOT membership.set_option
              OR pg_has_role(principal.oid, current_user::regrole, 'MEMBER')
              OR (
                  pg_has_role(principal.oid, 'bursar_client', 'MEMBER')
                  AND pg_has_role(principal.oid, 'bursar_operator', 'MEMBER')
              )
          )
    ) THEN
        RAISE EXCEPTION 'a Bursar caller principal or membership is unsafe'
            USING ERRCODE = '55000';
    END IF;
END
$$;

-- All tenant helpers are defined by 025. The later storage helpers run
-- only for operators. Triggers were attached by the migration owner and
-- need no direct EXECUTE grant to a runtime role.
DO $$
DECLARE
    v_helpers text;
BEGIN
    SELECT string_agg(oid::regprocedure::text, ', ')
    INTO v_helpers
    FROM pg_proc
    WHERE pronamespace = 'bursar'::regnamespace
      AND NOT prosecdef AND prorettype <> 'trigger'::regtype;
    EXECUTE 'GRANT EXECUTE ON FUNCTION ' || v_helpers || ' TO bursar_runtime';
END
$$;
