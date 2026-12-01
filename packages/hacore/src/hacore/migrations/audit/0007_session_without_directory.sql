-- ADR 098 O1: a sign-in of the Claude connector with a Home Assistant account lasts
-- XOMTRA_SESSION_DAYS (180 by default) only while xomtra sees HA's user directory, i.e.
-- the admin GUI listed the user within the last day (access.ha_directory_sync, every
-- 5 minutes with an administrator token of HA). Without the directory a user removed or
-- deactivated in HA would keep the connector: then the sign-in ends at the latest
-- 30 days after it started. The end is worked out at every check, so a directory that
-- appears later lengthens a sign-in again and one that goes away shortens it.
CREATE OR REPLACE FUNCTION access.session_ends(provider text, created timestamptz,
  expires timestamptz, listed timestamptz)
RETURNS timestamptz
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $f$
  SELECT CASE
    WHEN provider IS DISTINCT FROM 'ha' OR listed >= now() - interval '24 hours' THEN expires
    ELSE least(expires, created + interval '720 hours') END
$f$;
REVOKE ALL ON FUNCTION access.session_ends(text, timestamptz, timestamptz, timestamptz)
  FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.session_ends(text, timestamptz, timestamptz, timestamptz)
  TO ${audit_admin_user};

-- Same results as before, with the end above in expires_at.
CREATE OR REPLACE FUNCTION access.session_touch(sid text, provider text, sub text,
  user_name text, days integer)
RETURNS TABLE (id text, idp text, subject text, name text, created_at timestamptz,
  expires_at timestamptz, last_used_at timestamptz, revoked_at timestamptz, revoked_by text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH touched AS (
    INSERT INTO access.session AS s (id, idp, subject, name, expires_at, last_used_at)
    VALUES (sid, provider, sub, left(user_name, 200),
      now() + make_interval(days => least(greatest(days, 1), 365)), now())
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
  SELECT t.id, t.idp, t.subject, t.name, t.created_at,
    access.session_ends(t.idp, t.created_at, t.expires_at, u.directory_at),
    t.last_used_at, t.revoked_at, t.revoked_by, coalesce(u.is_admin, false), u.role,
    coalesce(u.is_active, true)
  FROM touched t LEFT JOIN access.ha_user u ON u.ha_user_id = t.subject
$f$;
