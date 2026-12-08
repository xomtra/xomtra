-- ADR 126 C, E (RM-043 PR 4a-1): a connector is created pending, without a role, with
-- the callback used at its sign-in and the hash of its pairing code; the admin GUI
-- confirms it (access.session_confirm, 0012). Until then its effective role is none.

-- A sign-in with a callback whose platform is known (B-S11: without a host, no
-- session) and the hash of its six-digit code, sha256('<session id>:<code>'). The MCP
-- server derives the code from the session id with its own key and never stores it.
CREATE OR REPLACE FUNCTION access.session_touch(sid text, provider text, sub text,
  user_name text, days integer, cb text, pairing text)
RETURNS TABLE (id text, idp text, subject text, name text, created_at timestamptz,
  expires_at timestamptz, last_used_at timestamptz, revoked_at timestamptz, revoked_by text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
#variable_conflict use_column
BEGIN
  -- Stored as validated: a longer callback is refused, never cut (review of #279).
  IF access.callback_platform(cb) IS NULL OR length(cb) > 2000 THEN
    RAISE EXCEPTION 'a connector needs an https or loopback callback'
      USING ERRCODE = 'check_violation';
  END IF;
  IF pairing IS NULL OR pairing !~ '^[0-9a-f]{64}$' THEN
    RAISE EXCEPTION 'a connector needs the hash of its pairing code'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN QUERY
  WITH touched AS (
    INSERT INTO access.session AS s (id, idp, subject, name, expires_at, last_used_at,
      role, state, callback, pairing_hash)
    VALUES (sid, provider, sub, left(user_name, 200),
      now() + make_interval(days => least(greatest(days, 1), 365)), now(),
      NULL, 'pending', cb, pairing)
    -- A known session keeps its callback, code and state; only its use is recorded.
    ON CONFLICT ON CONSTRAINT session_pkey DO UPDATE SET last_used_at = CASE
        WHEN s.last_used_at IS NULL OR s.last_used_at < now() - interval '5 minutes'
        THEN now() ELSE s.last_used_at END
    RETURNING s.*
  )
  SELECT t.id, t.idp, t.subject, t.name, t.created_at,
    access.session_ends(t.idp, t.created_at, t.expires_at, u.directory_at),
    t.last_used_at, t.revoked_at, t.revoked_by
  FROM touched t LEFT JOIN access.ha_user u ON u.ha_user_id = t.subject;
END
$f$;
REVOKE ALL ON FUNCTION access.session_touch(text, text, text, text, integer, text, text)
  FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.session_touch(text, text, text, text, integer, text, text)
  TO ${audit_user};

-- The old form (MCP servers before 4a-1 during an upgrade) no longer creates confirmed
-- connectors: pending, without a role, callback or code, so it can never be confirmed.
CREATE OR REPLACE FUNCTION access.session_touch(sid text, provider text, sub text,
  user_name text, days integer)
RETURNS TABLE (id text, idp text, subject text, name text, created_at timestamptz,
  expires_at timestamptz, last_used_at timestamptz, revoked_at timestamptz, revoked_by text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH touched AS (
    INSERT INTO access.session AS s (id, idp, subject, name, expires_at, last_used_at,
      role, state)
    VALUES (sid, provider, sub, left(user_name, 200),
      now() + make_interval(days => least(greatest(days, 1), 365)), now(), NULL, 'pending')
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

-- access.session_access with the state, so the MCP server tells a pending connector
-- (show its pairing code) from one without access. A new function: the result type of
-- session_access cannot change in place, and older servers keep calling it.
CREATE OR REPLACE FUNCTION access.connector_access(sid text)
RETURNS TABLE (id text, idp text, subject text, name text, created_at timestamptz,
  expires_at timestamptz, last_used_at timestamptz, revoked_at timestamptz, revoked_by text,
  is_admin boolean, role text, is_active boolean, effective_role text, state text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT a.*, s.state
  FROM access.session_access(sid) a JOIN access.session s ON s.id = a.id
$f$;
REVOKE ALL ON FUNCTION access.connector_access(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.connector_access(text) TO ${audit_user};
