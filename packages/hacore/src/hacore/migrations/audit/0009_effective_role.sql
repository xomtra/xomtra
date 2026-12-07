-- ADR 126 C: one effective role for every access (personal tokens and connector
-- sessions), worked out here only (access.effective_role), from the owner's role now,
-- the access's stored role and its state:
--
--   owner without a role or inactive -> none (whoami)
--   state not 'confirmed' (pending)  -> none
--   stored role NULL                 -> none
--   owner xomtra.Admin               -> the stored role
--   any other owner role R           -> R
--
-- With Home Assistant accounts (mode ha) the owner's role also depends on how fresh
-- HA's user directory is (O13, C2): xomtra.Admin holds only while the directory is
-- younger than 7 days (then xomtra.Reader), every role only while it is younger than
-- 30 days (then none). xomtra's own HA account is no administrator (ADR 126 D), so the
-- directory comes from the sign-ins of HA administrators to the admin GUI. The add-on
-- (Ingress) lists it through the Supervisor and has no deadlines (HLD 9).

-- When the admin GUI last recorded HA's user directory. It starts at this upgrade, so
-- an installation gets the full deadlines from now on.
-- deadlines: false only where the admin GUI runs behind Ingress (the add-on).
CREATE TABLE IF NOT EXISTS access.ha_directory (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  listed_at timestamptz NOT NULL DEFAULT now(),
  deadlines boolean NOT NULL DEFAULT true
);
INSERT INTO access.ha_directory (singleton) VALUES (true) ON CONFLICT DO NOTHING;
GRANT SELECT ON access.ha_directory TO ${audit_admin_user};

-- Set by the admin GUI from its sign-in mode (false only behind Ingress); true if the
-- value changed (the admin GUI audits that).
CREATE OR REPLACE FUNCTION access.ha_directory_deadlines(enabled boolean)
RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH changed AS (
    UPDATE access.ha_directory SET deadlines = enabled
    WHERE deadlines IS DISTINCT FROM enabled
    RETURNING 1
  )
  SELECT count(*) > 0 FROM changed
$f$;
REVOKE ALL ON FUNCTION access.ha_directory_deadlines(boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.ha_directory_deadlines(boolean) TO ${audit_admin_user};

CREATE OR REPLACE FUNCTION access.ha_directory_sync(users jsonb)
RETURNS integer
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH listed AS (
    SELECT x ->> 'id' AS id, coalesce((x ->> 'is_active')::boolean, true) AS is_active,
      coalesce((x ->> 'is_admin')::boolean, false) AS is_admin
    FROM jsonb_array_elements(users) AS x
  ), stamp AS (
    UPDATE access.ha_directory SET listed_at = now()
    WHERE jsonb_array_length(users) > 0
    RETURNING 1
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

-- The owner's role now, with the deadlines of the directory for HA accounts.
CREATE OR REPLACE FUNCTION access.owner_role(p text)
RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT CASE
    WHEN s.r IS NULL OR p NOT LIKE 'ha:%' OR NOT s.deadlines THEN s.r
    WHEN NOT coalesce(s.listed > now() - interval '30 days', false) THEN NULL
    WHEN s.r = 'xomtra.Admin' AND NOT coalesce(s.listed > now() - interval '7 days', false)
      THEN 'xomtra.Reader'
    ELSE s.r
  END
  -- No row (never listed): no deadline is met.
  FROM (SELECT access.principal_role(p) AS r, d.listed_at AS listed,
      coalesce(d.deadlines, true) AS deadlines
    FROM (SELECT 1) one LEFT JOIN access.ha_directory d ON true) s
$f$;

CREATE OR REPLACE FUNCTION access.effective_role(p text, stored text, state text)
RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT CASE
    WHEN s.o IS NULL OR stored IS NULL OR state IS DISTINCT FROM 'confirmed' THEN NULL
    WHEN s.o = 'xomtra.Admin' THEN stored
    -- An Admin with an old directory (7-30 days): Admin accesses act as Reader, an
    -- access with another stored role keeps it (no more than it had).
    WHEN s.o = 'xomtra.Reader' AND access.principal_role(p) = 'xomtra.Admin' THEN
      CASE WHEN stored = 'xomtra.Admin' THEN 'xomtra.Reader' ELSE stored END
    ELSE s.o
  END
  FROM (SELECT access.owner_role(p) AS o) s
$f$;
REVOKE ALL ON FUNCTION access.owner_role(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION access.effective_role(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.owner_role(text) TO ${audit_admin_user};
GRANT EXECUTE ON FUNCTION access.effective_role(text, text, text) TO ${audit_admin_user};

-- A personal token: its effective role (with the deadlines): the stored role only when
-- the owner is xomtra.Admin, otherwise the owner's role whatever is stored (ADR 126 C:
-- a non-admin always has their own role). A token without an owner (issued before
-- ADR 097 B) keeps its fixed role until it ends: 30 days after this upgrade at the
-- latest; the admin GUI shows it to convert or revoke.
UPDATE access.token
SET expires_at = least(coalesce(expires_at, 'infinity'), now() + interval '30 days')
WHERE user_principal IS NULL AND revoked_at IS NULL;

-- A token inserted without an owner after this upgrade (only the development mode
-- without sign-in issues one) ends within 30 days too (review of #264, N264-1).
CREATE OR REPLACE FUNCTION access.token_without_owner()
RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  NEW.expires_at := least(coalesce(NEW.expires_at, 'infinity'), now() + interval '30 days');
  RETURN NEW;
END
$f$;
REVOKE ALL ON FUNCTION access.token_without_owner() FROM PUBLIC;
DROP TRIGGER IF EXISTS token_without_owner ON access.token;
CREATE TRIGGER token_without_owner BEFORE INSERT ON access.token
  FOR EACH ROW WHEN (NEW.user_principal IS NULL) EXECUTE FUNCTION access.token_without_owner();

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
  )
  SELECT t.id, t.owner, t.description, t.role, t.created_at, t.created_by, t.expires_at,
    t.revoked_at, t.revoked_by, t.last_used_at, t.user_principal,
    CASE WHEN t.user_principal IS NULL THEN t.role
      ELSE access.effective_role(t.user_principal, t.role, 'confirmed') END
  FROM touched t
$f$;

-- A connector session: its stored role and state (ADR 126 C). Existing sessions become
-- confirmed with the stored role xomtra.Admin, which means the owner's own role (as
-- before). A row inserted without them is pending with no role (fail-closed); until the
-- confirmation with a pairing code (RM-043 PR 3, 4a) only access.session_touch creates
-- connector sessions, and it sets both explicitly.
ALTER TABLE access.session ADD COLUMN IF NOT EXISTS role text DEFAULT 'xomtra.Admin';
ALTER TABLE access.session ADD COLUMN IF NOT EXISTS state text NOT NULL DEFAULT 'confirmed';
ALTER TABLE access.session ALTER COLUMN role DROP DEFAULT;
ALTER TABLE access.session ALTER COLUMN state SET DEFAULT 'pending';

-- As in 0007, with the stored role and state of a new session set explicitly.
CREATE OR REPLACE FUNCTION access.session_touch(sid text, provider text, sub text,
  user_name text, days integer)
RETURNS TABLE (id text, idp text, subject text, name text, created_at timestamptz,
  expires_at timestamptz, last_used_at timestamptz, revoked_at timestamptz, revoked_by text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH touched AS (
    INSERT INTO access.session AS s (id, idp, subject, name, expires_at, last_used_at,
      role, state)
    VALUES (sid, provider, sub, left(user_name, 200),
      now() + make_interval(days => least(greatest(days, 1), 365)), now(),
      'xomtra.Admin', 'confirmed')
    ON CONFLICT (id) DO UPDATE SET last_used_at = CASE
        WHEN s.last_used_at IS NULL OR s.last_used_at < now() - interval '5 minutes' THEN now()
        ELSE s.last_used_at END
    RETURNING s.*
  )
  SELECT t.id, t.idp, t.subject, t.name, t.created_at,
    access.session_ends(t.idp, t.created_at, t.expires_at, u.directory_at),
    t.last_used_at, t.revoked_at, t.revoked_by
  FROM touched t LEFT JOIN access.ha_user u ON u.ha_user_id = t.subject
$f$;

-- access.session_check with the effective role; a new function, because the result
-- type of the old one cannot change in place (its baseline also runs over 0.10/0.11).
-- The MCP server reads sessions through this one; session_check stays for older
-- servers during a rolling upgrade and returns the same session without the role.
CREATE OR REPLACE FUNCTION access.session_access(sid text)
RETURNS TABLE (id text, idp text, subject text, name text, created_at timestamptz,
  expires_at timestamptz, last_used_at timestamptz, revoked_at timestamptz, revoked_by text,
  is_admin boolean, role text, is_active boolean, effective_role text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH touched AS (
    UPDATE access.session s SET last_used_at = CASE
        WHEN s.last_used_at IS NULL OR s.last_used_at < now() - interval '5 minutes' THEN now()
        ELSE s.last_used_at END
    WHERE s.id = sid AND s.kind = 'connector'
    RETURNING s.*
  )
  SELECT t.id, t.idp, t.subject, t.name, t.created_at,
    access.session_ends(t.idp, t.created_at, t.expires_at, u.directory_at),
    t.last_used_at, t.revoked_at, t.revoked_by, coalesce(u.is_admin, false), u.role,
    coalesce(u.is_active, true),
    access.effective_role(t.idp || ':' || t.subject, t.role, t.state)
  FROM touched t LEFT JOIN access.ha_user u ON u.ha_user_id = t.subject
$f$;
REVOKE ALL ON FUNCTION access.session_access(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.session_access(text) TO ${audit_user};
