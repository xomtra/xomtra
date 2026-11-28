#!/bin/sh
# Idempotently creates the roles and databases of xomtra (runs on every `up`, so that
# existing installations get databases added by newer versions). Passwords are kept in
# sync with .env.
set -eu
: "${PGHOST:?}" "${PGPASSWORD:?}"
: "${DUCKLAKE_DB:?}" "${DUCKLAKE_USER:?}" "${DUCKLAKE_PASSWORD:?}"
: "${OPS_USER:?}" "${OPS_PASSWORD:?}" "${DAGSTER_DB:?}" "${SQLMESH_DB:?}"
: "${AUDIT_DB:?}" "${AUDIT_USER:?}" "${AUDIT_PASSWORD:?}"
: "${AUDIT_ADMIN_USER:?}" "${AUDIT_ADMIN_PASSWORD:?}"
AUDIT_RETENTION_DAYS=${AUDIT_RETENTION_DAYS:-90}
case $AUDIT_RETENTION_DAYS in
  '' | *[!0-9]*) echo "AUDIT_RETENTION_DAYS must be a whole number of days" >&2; exit 1 ;;
esac

ensure() { # role password database...
  role=$1 pwd=$2
  shift 2
  psql -v ON_ERROR_STOP=1 -U postgres -d postgres -v usr="$role" -v pwd="$pwd" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN', :'usr')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'usr') \gexec
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L', :'usr', :'pwd') \gexec
SQL
  for db in "$@"; do
    psql -v ON_ERROR_STOP=1 -U postgres -d postgres -v usr="$role" -v db="$db" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'usr')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db') \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db') \gexec
SQL
  done
}

ensure "$DUCKLAKE_USER" "$DUCKLAKE_PASSWORD" "$DUCKLAKE_DB"
# DuckLake retries a commit when another writer took its snapshot id (the stream and the
# jobs write at the same time), and Postgres would log every retry as an ERROR
# ("duplicate key ... ducklake_snapshot_pkey"). Errors of the catalog reach the services
# as exceptions and are logged there, so the server log keeps only FATAL for it.
psql -v ON_ERROR_STOP=1 -U postgres -d postgres -v db="$DUCKLAKE_DB" <<'SQL'
SELECT format('ALTER DATABASE %I SET log_min_messages = %L', :'db', 'fatal') \gexec
SQL
# OPS_DB: runs and cursors of the built-in worker (lite edition, ADR 050).
ensure "$OPS_USER" "$OPS_PASSWORD" "$DAGSTER_DB" "$SQLMESH_DB" "${OPS_DB:-ops}"

# Audit of MCP tool calls (ADR 040): the database and table belong to postgres; the MCP
# server's role may only connect and INSERT, so it can neither read nor change history.
ensure "$AUDIT_USER" "$AUDIT_PASSWORD"
# The admin GUI reads the audit and records its own page views (SELECT + INSERT).
ensure "$AUDIT_ADMIN_USER" "$AUDIT_ADMIN_PASSWORD"
psql -v ON_ERROR_STOP=1 -U postgres -d postgres -v db="$AUDIT_DB" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER postgres', :'db')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db') \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db') \gexec
SQL
psql -v ON_ERROR_STOP=1 -U postgres -d "$AUDIT_DB" -v usr="$AUDIT_USER" -v db="$AUDIT_DB" \
  -v adm="$AUDIT_ADMIN_USER" -v ops="$OPS_USER" -v days="$AUDIT_RETENTION_DAYS" <<'SQL'
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA IF NOT EXISTS audit AUTHORIZATION postgres;
CREATE TABLE IF NOT EXISTS audit.tool_call (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  ts          timestamptz NOT NULL,
  subject     text,
  username    text,
  roles       text[] NOT NULL DEFAULT '{}',
  client_id   text,
  tool        text NOT NULL,
  arguments   jsonb NOT NULL DEFAULT '{}',
  decision    text NOT NULL CHECK (decision IN ('allowed', 'denied')),
  outcome     text NOT NULL CHECK (outcome IN ('ok', 'denied', 'error')),
  error       text,
  row_count   integer,
  duration_ms integer
);
CREATE INDEX IF NOT EXISTS tool_call_ts ON audit.tool_call (ts);
-- Identity provider of the caller: entra | ha | token (ADR 053, 059); NULL before 1c.1.
ALTER TABLE audit.tool_call ADD COLUMN IF NOT EXISTS idp text;
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'db', :'usr') \gexec
SELECT format('GRANT USAGE ON SCHEMA audit TO %I', :'usr') \gexec
SELECT format('GRANT INSERT ON audit.tool_call TO %I', :'usr') \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'db', :'adm') \gexec
SELECT format('GRANT USAGE ON SCHEMA audit TO %I', :'adm') \gexec
SELECT format('GRANT SELECT, INSERT ON audit.tool_call TO %I', :'adm') \gexec
-- Retention (ADR 040): only records older than AUDIT_RETENTION_DAYS (0 = keep all) can be
-- deleted, by a function owned by postgres. The MCP server calls it once a day; its role
-- still cannot delete or read anything else, so recent history cannot be erased.
SELECT format($f$
CREATE OR REPLACE FUNCTION audit.purge_expired() RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $b$
  WITH gone AS (
    DELETE FROM audit.tool_call
    WHERE %1$s > 0 AND ts < now() - make_interval(days => %1$s)
    RETURNING 1)
  SELECT count(*) FROM gone
$b$$f$, :'days'::integer) \gexec
REVOKE ALL ON FUNCTION audit.purge_expired() FROM PUBLIC;
SELECT format('GRANT EXECUTE ON FUNCTION audit.purge_expired() TO %I, %I', :'usr', :'adm') \gexec

-- Personal access tokens of the local access mode (ADR 056, 059). Only SHA-256 hashes
-- are stored. The admin GUI lists, issues and revokes (no DELETE: history stays); the
-- MCP server may only call access.verify_token(), which returns a valid token's row and
-- records its last use, so it can neither list nor change tokens.
CREATE SCHEMA IF NOT EXISTS access AUTHORIZATION postgres;
CREATE TABLE IF NOT EXISTS access.token (
  id           text PRIMARY KEY,
  token_hash   bytea NOT NULL UNIQUE,
  owner        text NOT NULL,
  description  text NOT NULL,
  role         text NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  created_by   text,
  expires_at   timestamptz,
  revoked_at   timestamptz,
  revoked_by   text,
  last_used_at timestamptz
);
-- access.verify_token() is defined below, with the users of xomtra (ADR 097 B).
SELECT format('GRANT USAGE ON SCHEMA access TO %I, %I', :'usr', :'adm') \gexec
SELECT format('GRANT SELECT, INSERT ON access.token TO %I', :'adm') \gexec
SELECT format('GRANT UPDATE (revoked_at, revoked_by) ON access.token TO %I', :'adm') \gexec

-- Claude connector with Home Assistant sign-in (ADR 081). ha_user: HA users who tried to
-- sign in and the role an admin gave them (NULL = no access; HA administrators always
-- get the admin role). session: one row per sign-in, keyed by the id of the HA refresh
-- token of that sign-in (revoked in HA right after it); it ends at expires_at or when an
-- admin disconnects it. The MCP server may only call the functions below; the admin GUI
-- lists, sets roles, disconnects.
CREATE TABLE IF NOT EXISTS access.ha_user (
  ha_user_id    text PRIMARY KEY,
  name          text NOT NULL,
  is_admin      boolean NOT NULL DEFAULT false,
  role          text,
  first_seen_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at  timestamptz,
  changed_at    timestamptz,
  changed_by    text
);
-- is_active/directory_at: HA's user directory as the admin GUI (not the MCP server, which
-- holds no HA token, ADR 098) last listed it; true until a listing shows otherwise.
ALTER TABLE access.ha_user ADD COLUMN IF NOT EXISTS is_active boolean NOT NULL DEFAULT true;
ALTER TABLE access.ha_user ADD COLUMN IF NOT EXISTS directory_at timestamptz;
CREATE TABLE IF NOT EXISTS access.session (
  id           text PRIMARY KEY,
  idp          text NOT NULL,
  subject      text NOT NULL,
  name         text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL,
  last_used_at timestamptz,
  revoked_at   timestamptz,
  revoked_by   text
);
CREATE OR REPLACE FUNCTION access.ha_user_seen(user_id text, user_name text, admin boolean)
RETURNS text
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  INSERT INTO access.ha_user AS u (ha_user_id, name, is_admin, last_seen_at)
  VALUES (user_id, left(user_name, 200), admin, now())
  ON CONFLICT (ha_user_id) DO UPDATE SET name = EXCLUDED.name, is_admin = EXCLUDED.is_admin,
    is_active = true,
    last_seen_at = CASE
      WHEN u.last_seen_at IS NULL OR u.last_seen_at < now() - interval '5 minutes' THEN now()
      ELSE u.last_seen_at END
  RETURNING u.role
$f$;
CREATE OR REPLACE FUNCTION access.session_touch(sid text, provider text, sub text,
  user_name text, days integer)
RETURNS TABLE (id text, idp text, subject text, name text, created_at timestamptz,
  expires_at timestamptz, last_used_at timestamptz, revoked_at timestamptz, revoked_by text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  INSERT INTO access.session AS s (id, idp, subject, name, expires_at, last_used_at)
  VALUES (sid, provider, sub, left(user_name, 200),
    now() + make_interval(days => least(greatest(days, 1), 365)), now())
  ON CONFLICT (id) DO UPDATE SET last_used_at = CASE
      WHEN s.last_used_at IS NULL OR s.last_used_at < now() - interval '5 minutes' THEN now()
      ELSE s.last_used_at END
  RETURNING s.id, s.idp, s.subject, s.name, s.created_at, s.expires_at, s.last_used_at,
    s.revoked_at, s.revoked_by
$f$;
-- 0.10 returned no is_active: a changed result type needs the function dropped first.
DO $d$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'access' AND p.proname = 'session_check'
               AND NOT 'is_active' = ANY (coalesce(p.proargnames, '{}'))) THEN
    DROP FUNCTION access.session_check(text);
  END IF;
END $d$;
CREATE OR REPLACE FUNCTION access.session_check(sid text)
RETURNS TABLE (id text, idp text, subject text, name text, created_at timestamptz,
  expires_at timestamptz, last_used_at timestamptz, revoked_at timestamptz, revoked_by text,
  is_admin boolean, role text, is_active boolean)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH touched AS (
    UPDATE access.session s SET last_used_at = CASE
        WHEN s.last_used_at IS NULL OR s.last_used_at < now() - interval '5 minutes' THEN now()
        ELSE s.last_used_at END
    WHERE s.id = sid
    RETURNING s.*
  )
  SELECT t.id, t.idp, t.subject, t.name, t.created_at, t.expires_at, t.last_used_at,
    t.revoked_at, t.revoked_by, coalesce(u.is_admin, false), u.role,
    coalesce(u.is_active, true)
  FROM touched t LEFT JOIN access.ha_user u ON u.ha_user_id = t.subject
$f$;
-- The admin GUI records HA's user directory (config/auth/list, ADR 098): users listed
-- get their state, users who signed in before and are no longer listed are inactive.
CREATE OR REPLACE FUNCTION access.ha_directory_sync(users jsonb)
RETURNS integer
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH listed AS (
    SELECT x ->> 'id' AS id, coalesce((x ->> 'is_active')::boolean, true) AS is_active,
      coalesce((x ->> 'is_admin')::boolean, false) AS is_admin
    FROM jsonb_array_elements(users) AS x
  ), changed AS (
    UPDATE access.ha_user u
    SET is_active = coalesce(l.is_active, false),
      is_admin = coalesce(l.is_admin, u.is_admin),
      directory_at = now()
    FROM access.ha_user u2 LEFT JOIN listed l ON l.id = u2.ha_user_id
    WHERE u.ha_user_id = u2.ha_user_id AND jsonb_array_length(users) > 0
    RETURNING 1
  )
  SELECT count(*)::integer FROM changed
$f$;
REVOKE ALL ON FUNCTION access.ha_directory_sync(jsonb) FROM PUBLIC;
SELECT format('GRANT EXECUTE ON FUNCTION access.ha_directory_sync(jsonb) TO %I', :'adm') \gexec
REVOKE ALL ON FUNCTION access.session_check(text) FROM PUBLIC;
SELECT format('GRANT EXECUTE ON FUNCTION access.session_check(text) TO %I', :'usr') \gexec
REVOKE ALL ON FUNCTION access.ha_user_seen(text, text, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION access.session_touch(text, text, text, text, integer) FROM PUBLIC;
SELECT format('GRANT EXECUTE ON FUNCTION access.ha_user_seen(text, text, boolean) TO %I', :'usr') \gexec
SELECT format('GRANT EXECUTE ON FUNCTION access.session_touch(text, text, text, text, integer) TO %I', :'usr') \gexec
SELECT format('GRANT SELECT ON access.ha_user, access.session TO %I', :'adm') \gexec
SELECT format('GRANT UPDATE (role, changed_at, changed_by) ON access.ha_user TO %I', :'adm') \gexec
SELECT format('GRANT UPDATE (revoked_at, revoked_by) ON access.session TO %I', :'adm') \gexec

-- What a role may read, set in the admin GUI (ADR 097): hidden domains and entities,
-- exceptions, state attributes, views and row limit. Today only xomtra.Reader has a
-- page; the table is keyed by role for further roles. An append-only history; the
-- latest row of a role is in force (value NULL = the defaults of the policy file). The
-- admin GUI reads and appends; the MCP server may only call access.role_grants().
CREATE TABLE IF NOT EXISTS access.role_grant_change (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  role       text NOT NULL,
  value      jsonb,
  changed_at timestamptz NOT NULL DEFAULT now(),
  changed_by text,
  reason     text
);
CREATE INDEX IF NOT EXISTS role_grant_change_role ON access.role_grant_change (role, id);
CREATE OR REPLACE FUNCTION access.role_grants()
RETURNS TABLE (role text, value jsonb)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT DISTINCT ON (c.role) c.role, c.value
  FROM access.role_grant_change c ORDER BY c.role, c.id DESC
$f$;
REVOKE ALL ON FUNCTION access.role_grants() FROM PUBLIC;
SELECT format('GRANT EXECUTE ON FUNCTION access.role_grants() TO %I, %I', :'usr', :'adm') \gexec
SELECT format('GRANT SELECT, INSERT ON access.role_grant_change TO %I', :'adm') \gexec

-- Users and roles of xomtra (ADR 097 B, ADR 098). Home Assistant and Entra ID only say
-- who someone is; xomtra gives the role. A user is a principal: 'ha:<HA user id>' (the
-- rows of access.ha_user: HA administrators are xomtra.Admin, others get the role an
-- admin gave them) or 'entra:<tenant id>:<object id>' (access.entra_user). One role per
-- user; NULL = no access yet. access.role lists the roles (built-in: Admin, Reader).
CREATE TABLE IF NOT EXISTS access.role (
  name        text PRIMARY KEY,
  description text,
  builtin     boolean NOT NULL DEFAULT false,
  created_at  timestamptz NOT NULL DEFAULT now(),
  created_by  text,
  deleted_at  timestamptz
);
INSERT INTO access.role (name, description, builtin) VALUES
  ('xomtra.Admin', 'Everything; fixed', true),
  ('xomtra.Reader', 'The data without what an admin hides; own tokens', true)
ON CONFLICT (name) DO NOTHING;
CREATE TABLE IF NOT EXISTS access.entra_user (
  principal     text PRIMARY KEY,
  name          text NOT NULL DEFAULT '',
  username      text,
  role          text,
  is_active     boolean NOT NULL DEFAULT true,
  first_seen_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at  timestamptz,
  changed_at    timestamptz,
  changed_by    text
);
-- An Entra user who signs in. A new row takes the app role of the sign-in as its first
-- role (installations from before ADR 097 B keep their admins); afterwards only xomtra
-- changes it.
CREATE OR REPLACE FUNCTION access.entra_user_seen(p text, user_name text, user_login text,
  app_role text)
RETURNS text
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  INSERT INTO access.entra_user AS u (principal, name, username, role, last_seen_at)
  VALUES (p, left(coalesce(user_name, ''), 200), left(user_login, 200),
    CASE WHEN app_role IN ('xomtra.Admin', 'xomtra.Reader') THEN app_role END, now())
  ON CONFLICT (principal) DO UPDATE SET name = EXCLUDED.name, username = EXCLUDED.username,
    last_seen_at = CASE
      WHEN u.last_seen_at IS NULL OR u.last_seen_at < now() - interval '5 minutes' THEN now()
      ELSE u.last_seen_at END
  RETURNING CASE WHEN u.is_active THEN u.role END
$f$;
-- The role of a principal now (NULL: none, inactive or unknown).
CREATE OR REPLACE FUNCTION access.principal_role(p text)
RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT CASE
    WHEN p LIKE 'ha:%' THEN (
      SELECT CASE WHEN NOT u.is_active THEN NULL WHEN u.is_admin THEN 'xomtra.Admin'
        ELSE u.role END
      FROM access.ha_user u WHERE u.ha_user_id = substr(p, 4))
    WHEN p LIKE 'entra:%' THEN (
      SELECT CASE WHEN e.is_active THEN e.role END
      FROM access.entra_user e WHERE e.principal = p)
  END
$f$;
REVOKE ALL ON FUNCTION access.entra_user_seen(text, text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION access.principal_role(text) FROM PUBLIC;
SELECT format('GRANT EXECUTE ON FUNCTION access.entra_user_seen(text, text, text, text) TO %I, %I', :'usr', :'adm') \gexec
SELECT format('GRANT EXECUTE ON FUNCTION access.principal_role(text) TO %I', :'adm') \gexec
SELECT format('GRANT EXECUTE ON FUNCTION access.ha_user_seen(text, text, boolean) TO %I', :'adm') \gexec
SELECT format('GRANT SELECT ON access.role, access.entra_user TO %I', :'adm') \gexec
SELECT format('GRANT UPDATE (role, is_active, changed_at, changed_by) ON access.entra_user TO %I', :'adm') \gexec

-- A token has the role of the user who issued it (as in Home Assistant), at most the
-- role in its column role (the cap: 'xomtra.Reader' limits it, 'xomtra.Admin' does
-- not). Tokens from before (user_principal NULL) keep the fixed role they were issued
-- with until an admin revokes them.
ALTER TABLE access.token ADD COLUMN IF NOT EXISTS user_principal text;
CREATE INDEX IF NOT EXISTS token_user ON access.token (user_principal);
DO $d$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'access' AND p.proname = 'verify_token'
               AND NOT 'effective_role' = ANY (coalesce(p.proargnames, '{}'))) THEN
    DROP FUNCTION access.verify_token(bytea);
  END IF;
END $d$;
CREATE OR REPLACE FUNCTION access.verify_token(digest bytea)
RETURNS TABLE (id text, owner text, description text, role text, created_at timestamptz,
  created_by text, expires_at timestamptz, revoked_at timestamptz, revoked_by text,
  last_used_at timestamptz, user_principal text, effective_role text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH touched AS (
    UPDATE access.token t
    SET last_used_at = CASE
      WHEN t.last_used_at IS NULL OR t.last_used_at < now() - interval '5 minutes' THEN now()
      ELSE t.last_used_at END
    WHERE t.token_hash = digest AND t.revoked_at IS NULL
      AND (t.expires_at IS NULL OR t.expires_at > now())
    RETURNING t.*
  ), owner_role AS (
    SELECT t.*, CASE WHEN t.user_principal IS NULL THEN t.role
      ELSE access.principal_role(t.user_principal) END AS user_role
    FROM touched t
  )
  SELECT o.id, o.owner, o.description, o.role, o.created_at, o.created_by, o.expires_at,
    o.revoked_at, o.revoked_by, o.last_used_at, o.user_principal,
    CASE WHEN o.user_role IS NULL THEN NULL
      WHEN o.role = 'xomtra.Admin' THEN o.user_role
      WHEN o.user_role = 'xomtra.Admin' THEN o.role
      ELSE o.user_role END
  FROM owner_role o
$f$;
REVOKE ALL ON FUNCTION access.verify_token(bytea) FROM PUBLIC;
SELECT format('GRANT EXECUTE ON FUNCTION access.verify_token(bytea) TO %I', :'usr') \gexec

-- Sessions of the admin GUI are rows of access.session too (kind 'admin', ADR 098 N5):
-- the cookie carries only their id, so signing out, disconnecting a user everywhere and
-- a changed role take effect at once. The MCP server checks connector sessions only.
ALTER TABLE access.session ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'connector';
CREATE INDEX IF NOT EXISTS session_subject ON access.session (subject);
CREATE OR REPLACE FUNCTION access.session_check(sid text)
RETURNS TABLE (id text, idp text, subject text, name text, created_at timestamptz,
  expires_at timestamptz, last_used_at timestamptz, revoked_at timestamptz, revoked_by text,
  is_admin boolean, role text, is_active boolean)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH touched AS (
    UPDATE access.session s SET last_used_at = CASE
        WHEN s.last_used_at IS NULL OR s.last_used_at < now() - interval '5 minutes' THEN now()
        ELSE s.last_used_at END
    WHERE s.id = sid AND s.kind = 'connector'
    RETURNING s.*
  )
  SELECT t.id, t.idp, t.subject, t.name, t.created_at, t.expires_at, t.last_used_at,
    t.revoked_at, t.revoked_by, coalesce(u.is_admin, false), u.role,
    coalesce(u.is_active, true)
  FROM touched t LEFT JOIN access.ha_user u ON u.ha_user_id = t.subject
$f$;
SELECT format('GRANT INSERT ON access.session TO %I', :'adm') \gexec
SELECT format('GRANT UPDATE (last_used_at) ON access.session TO %I', :'adm') \gexec

-- One-time codes (ADR 098 N4): the setup link before Home Assistant is connected and the
-- first admin with Entra ID. 128 random bits, only the hash is stored, valid 24 hours,
-- used up by the first use. Issued by `xomtra-admin setup-link` (access to the server).
CREATE TABLE IF NOT EXISTS access.bootstrap (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  code_hash  bytea NOT NULL UNIQUE,
  purpose    text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,
  used_at    timestamptz,
  used_by    text
);
SELECT format('GRANT SELECT, INSERT ON access.bootstrap TO %I', :'adm') \gexec
SELECT format('GRANT UPDATE (used_at, used_by) ON access.bootstrap TO %I', :'adm') \gexec

-- Analysis settings changed in the admin GUI (ADR 060): an append-only history, the
-- latest row of a key is its value (NULL = back to the environment or the default). The
-- admin GUI reads and appends; the ingest (ops role) may only call
-- analysis.current_settings().
CREATE SCHEMA IF NOT EXISTS analysis AUTHORIZATION postgres;
CREATE TABLE IF NOT EXISTS analysis.setting_change (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  key        text NOT NULL,
  value      jsonb,
  changed_at timestamptz NOT NULL DEFAULT now(),
  changed_by text,
  reason     text
);
CREATE INDEX IF NOT EXISTS setting_change_key ON analysis.setting_change (key, id);
CREATE OR REPLACE FUNCTION analysis.current_settings()
RETURNS TABLE (key text, value jsonb, changed_at timestamptz, changed_by text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT c.key, c.value, c.changed_at, c.changed_by FROM (
    SELECT DISTINCT ON (s.key) s.key, s.value, s.changed_at, s.changed_by
    FROM analysis.setting_change s ORDER BY s.key, s.id DESC) c
  WHERE c.value IS NOT NULL
$f$;
REVOKE ALL ON FUNCTION analysis.current_settings() FROM PUBLIC;
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'db', :'ops') \gexec
SELECT format('GRANT USAGE ON SCHEMA analysis TO %I, %I', :'adm', :'ops') \gexec
SELECT format('GRANT SELECT, INSERT ON analysis.setting_change TO %I', :'adm') \gexec
SELECT format('GRANT EXECUTE ON FUNCTION analysis.current_settings() TO %I, %I', :'adm', :'ops') \gexec

-- Dismissed findings (ADR 060 point 6): a pair of entities (correlation) or an entity
-- (anomaly, change point) the user does not want to see again, optionally until a date.
-- The admin GUI dismisses and undoes (no DELETE: history stays); the ingest flags the
-- matching findings `dismissed` after every run through analysis.active_dismissals().
CREATE TABLE IF NOT EXISTS analysis.finding_dismissal (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  finding_type      text NOT NULL,
  entity_id         text NOT NULL,
  related_entity_id text,
  reason            text,
  until             timestamptz,
  dismissed_at      timestamptz NOT NULL DEFAULT now(),
  dismissed_by      text,
  revoked_at        timestamptz,
  revoked_by        text
);
CREATE OR REPLACE FUNCTION analysis.active_dismissals()
RETURNS TABLE (finding_type text, entity_id text, related_entity_id text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT DISTINCT d.finding_type, d.entity_id, d.related_entity_id
  FROM analysis.finding_dismissal d
  WHERE d.revoked_at IS NULL AND (d.until IS NULL OR d.until > now())
$f$;
REVOKE ALL ON FUNCTION analysis.active_dismissals() FROM PUBLIC;
SELECT format('GRANT SELECT, INSERT ON analysis.finding_dismissal TO %I', :'adm') \gexec
SELECT format('GRANT UPDATE (revoked_at, revoked_by) ON analysis.finding_dismissal TO %I', :'adm') \gexec
SELECT format('GRANT EXECUTE ON FUNCTION analysis.active_dismissals() TO %I, %I', :'adm', :'ops') \gexec

-- Home Assistant connection entered in the admin GUI (compose edition, ADR 077): an
-- append-only history, the latest row is the connection. The token is encrypted with
-- XOMTRA_SETTINGS_KEY of the secrets volume. The admin GUI reads and appends; the MCP
-- server may only call setup.ha_status() (no token, ADR 098); the ingest may call
-- setup.ha_connection().
CREATE SCHEMA IF NOT EXISTS setup AUTHORIZATION postgres;
CREATE TABLE IF NOT EXISTS setup.ha_connection_change (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  url        text NOT NULL,
  token_enc  text NOT NULL,
  ha_version text,
  changed_at timestamptz NOT NULL DEFAULT now(),
  changed_by text
);
CREATE OR REPLACE FUNCTION setup.ha_connection()
RETURNS TABLE (url text, token_enc text, changed_at timestamptz, changed_by text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT c.url, c.token_enc, c.changed_at, c.changed_by
  FROM setup.ha_connection_change c ORDER BY c.id DESC LIMIT 1
$f$;
REVOKE ALL ON FUNCTION setup.ha_connection() FROM PUBLIC;
SELECT format('GRANT USAGE ON SCHEMA setup TO %I, %I, %I', :'adm', :'usr', :'ops') \gexec
SELECT format('GRANT SELECT, INSERT ON setup.ha_connection_change TO %I', :'adm') \gexec
SELECT format('GRANT EXECUTE ON FUNCTION setup.ha_connection() TO %I, %I', :'adm', :'ops') \gexec
-- Until 0.10 the MCP server could read the (encrypted) token too: no longer (ADR 098).
SELECT format('REVOKE EXECUTE ON FUNCTION setup.ha_connection() FROM %I', :'usr') \gexec
CREATE OR REPLACE FUNCTION setup.ha_status()
RETURNS TABLE (url text, ha_version text, changed_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT c.url, c.ha_version, c.changed_at
  FROM setup.ha_connection_change c ORDER BY c.id DESC LIMIT 1
$f$;
REVOKE ALL ON FUNCTION setup.ha_status() FROM PUBLIC;
SELECT format('GRANT EXECUTE ON FUNCTION setup.ha_status() TO %I, %I', :'adm', :'usr') \gexec

-- Home Assistant instance the data belongs to (ADR 096). Home Assistant gives API
-- clients no instance id, so xomtra gives the data its own UUID and recognises the
-- instance by a fingerprint: salted digests of random registry ids (devices, entities)
-- that only this instance has. One row is bound (released_at IS NULL); a reset of the
-- data releases it and binds the new instance. ha_instance_conflict: another instance
-- seen at the connection (the ingest stops writing). data_reset: requested resets of the
-- data; while one is unfinished nothing writes to the lake. The ingest (ops) may only
-- call the functions; the admin GUI reads, resets and binds.
CREATE TABLE IF NOT EXISTS setup.ha_instance (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  fingerprint   text[] NOT NULL,
  location_name text,
  ha_version    text,
  url           text,
  origin        text NOT NULL CHECK (origin IN ('connect', 'migration', 'lake', 'reset')),
  bound_at      timestamptz NOT NULL DEFAULT now(),
  bound_by      text,
  checked_at    timestamptz,
  released_at   timestamptz,
  released_by   text
);
CREATE UNIQUE INDEX IF NOT EXISTS ha_instance_one_bound ON setup.ha_instance ((true))
  WHERE released_at IS NULL;
CREATE TABLE IF NOT EXISTS setup.ha_instance_conflict (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  instance_id   uuid NOT NULL,
  url           text,
  location_name text,
  ha_version    text,
  fingerprint   text[] NOT NULL,
  seen_at       timestamptz NOT NULL DEFAULT now(),
  seen_by       text
);
CREATE INDEX IF NOT EXISTS ha_instance_conflict_seen ON setup.ha_instance_conflict (instance_id, seen_at);
CREATE TABLE IF NOT EXISTS setup.data_reset (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  old_instance uuid,
  new_instance uuid,
  backup       text NOT NULL CHECK (backup IN ('backed_up', 'exported', 'none')),
  requested_at timestamptz NOT NULL DEFAULT now(),
  requested_by text,
  finished_at  timestamptz,
  outcome      text CHECK (outcome IN ('ok', 'error')),
  error        text,
  result       jsonb
);
CREATE UNIQUE INDEX IF NOT EXISTS data_reset_one_running ON setup.data_reset ((true))
  WHERE finished_at IS NULL;
-- The bound instance (id NULL: none yet), whether a reset runs, and the latest conflict
-- seen after the last successful check.
CREATE OR REPLACE FUNCTION setup.ha_instance_state()
RETURNS TABLE (id uuid, fingerprint text[], location_name text, bound_at timestamptz,
  checked_at timestamptz, resetting boolean, conflict_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT i.id, i.fingerprint, i.location_name, i.bound_at, i.checked_at,
    EXISTS (SELECT FROM setup.data_reset r WHERE r.finished_at IS NULL),
    (SELECT max(c.seen_at) FROM setup.ha_instance_conflict c
     WHERE c.instance_id = i.id AND c.seen_at > coalesce(i.checked_at, i.bound_at))
  FROM (SELECT 1) one
  LEFT JOIN setup.ha_instance i ON i.released_at IS NULL
$f$;
-- Binds the data to an instance if none is bound and no reset runs; returns the bound
-- instance (the existing one if another process was first), NULL while a reset runs.
CREATE OR REPLACE FUNCTION setup.ha_instance_bind(fp text[], loc text, ver text, link text,
  how text, by_whom text)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
DECLARE
  found uuid;
BEGIN
  IF how NOT IN ('connect', 'migration', 'lake') THEN
    RAISE EXCEPTION 'origin % is not allowed here', how;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('xomtra:ha_instance'));
  IF EXISTS (SELECT FROM setup.data_reset r WHERE r.finished_at IS NULL) THEN
    RETURN NULL;
  END IF;
  SELECT i.id INTO found FROM setup.ha_instance i WHERE i.released_at IS NULL;
  IF found IS NULL THEN
    INSERT INTO setup.ha_instance (fingerprint, location_name, ha_version, url, origin,
      bound_by, checked_at)
    VALUES (fp[1:256], left(loc, 200), left(ver, 40), left(link, 300), how,
      left(by_whom, 200), CASE WHEN how = 'lake' THEN NULL ELSE now() END)
    RETURNING id INTO found;
  END IF;
  RETURN found;
END
$f$;
-- A successful check of the bound instance: refreshes the fingerprint (entities come and
-- go) at most every 10 minutes, or right away after a conflict.
CREATE OR REPLACE FUNCTION setup.ha_instance_checked(inst uuid, fp text[], loc text, ver text)
RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH done AS (
    UPDATE setup.ha_instance i SET fingerprint = fp[1:256],
      location_name = coalesce(left(loc, 200), i.location_name),
      ha_version = coalesce(left(ver, 40), i.ha_version), checked_at = now()
    WHERE i.id = inst AND i.released_at IS NULL AND (
      i.checked_at IS NULL OR i.checked_at < now() - interval '10 minutes'
      OR i.location_name IS DISTINCT FROM coalesce(left(loc, 200), i.location_name)
      OR EXISTS (SELECT FROM setup.ha_instance_conflict c
                 WHERE c.instance_id = i.id AND c.seen_at > i.checked_at))
    RETURNING 1)
  SELECT EXISTS (SELECT FROM done)
$f$;
-- Another instance at the connection; recorded at most every 10 minutes per instance.
CREATE OR REPLACE FUNCTION setup.ha_instance_conflict_seen(inst uuid, link text, loc text,
  ver text, fp text[], by_whom text)
RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  INSERT INTO setup.ha_instance_conflict (instance_id, url, location_name, ha_version,
    fingerprint, seen_by)
  SELECT inst, left(link, 300), left(loc, 200), left(ver, 40), fp[1:256], left(by_whom, 200)
  WHERE NOT EXISTS (SELECT FROM setup.ha_instance_conflict c
    WHERE c.instance_id = inst AND c.seen_at > now() - interval '10 minutes')
$f$;
REVOKE ALL ON FUNCTION setup.ha_instance_state() FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.ha_instance_bind(text[], text, text, text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.ha_instance_checked(uuid, text[], text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.ha_instance_conflict_seen(uuid, text, text, text, text[], text) FROM PUBLIC;
SELECT format('GRANT EXECUTE ON FUNCTION setup.ha_instance_state(), setup.ha_instance_bind(text[], text, text, text, text, text), setup.ha_instance_checked(uuid, text[], text, text), setup.ha_instance_conflict_seen(uuid, text, text, text, text[], text) TO %I, %I', :'adm', :'ops') \gexec
SELECT format('GRANT SELECT, INSERT ON setup.ha_instance, setup.data_reset TO %I', :'adm') \gexec
SELECT format('GRANT SELECT ON setup.ha_instance_conflict TO %I', :'adm') \gexec
SELECT format('GRANT UPDATE (released_at, released_by) ON setup.ha_instance TO %I', :'adm') \gexec
SELECT format('GRANT UPDATE (new_instance, finished_at, outcome, error, result) ON setup.data_reset TO %I', :'adm') \gexec

-- Answer guidelines sets of the admin page Answers (ADR 090). Factory sets live in the
-- code; custom sets here. answer_set: one row per custom set (no DELETE, deleted_at
-- hides it); answer_set_version: append-only history of name, description and text,
-- the latest row is the set; active_change: append-only, the latest row is the active
-- set (factory or custom id). The admin GUI reads and appends; the MCP server may only
-- call guidance.active_set().
CREATE SCHEMA IF NOT EXISTS guidance AUTHORIZATION postgres;
CREATE TABLE IF NOT EXISTS guidance.answer_set (
  id               text PRIMARY KEY,
  based_on         text,
  based_on_version integer,
  created_at       timestamptz NOT NULL DEFAULT now(),
  created_by       text,
  deleted_at       timestamptz,
  deleted_by       text
);
CREATE TABLE IF NOT EXISTS guidance.answer_set_version (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  set_id      text NOT NULL REFERENCES guidance.answer_set (id),
  name        text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 40),
  description text NOT NULL DEFAULT '' CHECK (char_length(description) <= 200),
  body        text NOT NULL CHECK (char_length(body) <= 8000),
  changed_at  timestamptz NOT NULL DEFAULT now(),
  changed_by  text
);
CREATE INDEX IF NOT EXISTS answer_set_version_set ON guidance.answer_set_version (set_id, id);
CREATE TABLE IF NOT EXISTS guidance.active_change (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  set_id     text NOT NULL,
  changed_at timestamptz NOT NULL DEFAULT now(),
  changed_by text
);
-- The active set: its id, and for a custom set its latest name and text. No row: nothing
-- chosen yet or the custom set was deleted (the MCP server then uses the default set).
CREATE OR REPLACE FUNCTION guidance.active_set()
RETURNS TABLE (set_id text, name text, body text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH a AS (SELECT c.set_id FROM guidance.active_change c ORDER BY c.id DESC LIMIT 1)
  SELECT a.set_id, NULL::text, NULL::text FROM a WHERE a.set_id LIKE 'factory:%'
  UNION ALL
  SELECT a.set_id, v.name, v.body FROM a
  JOIN guidance.answer_set s ON s.id = a.set_id AND s.deleted_at IS NULL
  JOIN LATERAL (SELECT x.name, x.body FROM guidance.answer_set_version x
                WHERE x.set_id = s.id ORDER BY x.id DESC LIMIT 1) v ON true
$f$;
REVOKE ALL ON FUNCTION guidance.active_set() FROM PUBLIC;
SELECT format('GRANT USAGE ON SCHEMA guidance TO %I, %I', :'adm', :'usr') \gexec
SELECT format('GRANT SELECT, INSERT ON guidance.answer_set, guidance.answer_set_version, guidance.active_change TO %I', :'adm') \gexec
SELECT format('GRANT UPDATE (deleted_at, deleted_by) ON guidance.answer_set TO %I', :'adm') \gexec
SELECT format('GRANT EXECUTE ON FUNCTION guidance.active_set() TO %I, %I', :'adm', :'usr') \gexec
SQL
echo "Postgres roles and databases are in place."
