-- ADR 126 E (RM-043 PR 3b): a pending connector is confirmed in the admin GUI with its
-- six-digit pairing code and a role. The MCP server records the callback and the hash of
-- the code with PR 4a; until then connector sessions are created confirmed
-- (access.session_touch) and nothing here is reached by a client.
ALTER TABLE access.session ADD COLUMN IF NOT EXISTS callback text;
ALTER TABLE access.session ADD COLUMN IF NOT EXISTS pairing_hash text;
ALTER TABLE access.session ADD COLUMN IF NOT EXISTS pairing_failures integer NOT NULL DEFAULT 0;
ALTER TABLE access.session ADD COLUMN IF NOT EXISTS confirmed_at timestamptz;
ALTER TABLE access.session ADD COLUMN IF NOT EXISTS confirmed_by text;

-- The platform of a callback (M4 of the review of #272: one normalisation for the admin
-- GUI, the confirmation and the MCP server): the lowercase host of an https callback;
-- 'loopback' only for http://127.0.0.1 and http://[::1] with any port; NULL for anything
-- else (another scheme, user info, an https host named loopback, a malformed URI). Hosts
-- are ASCII letters, digits, dots and hyphens only, so SQL and Python agree on lower().
CREATE OR REPLACE FUNCTION access.callback_platform(uri text)
RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $f$
  SELECT CASE
    WHEN m[3] IS NOT NULL AND substr(m[3], 2)::integer NOT BETWEEN 1 AND 65535 THEN NULL
    WHEN m[1] = 'http' AND m[2] IN ('127.0.0.1', '[::1]') THEN 'loopback'
    WHEN m[1] = 'https' AND lower(m[2]) <> 'loopback' AND m[2] !~ '^\[' THEN lower(m[2])
  END
  FROM (SELECT regexp_match(uri,
    '^(https?)://([A-Za-z0-9.-]+|\[[0-9a-fA-F:.]+\])(:[0-9]{1,5})?([/?#]|$)') AS m) x
$f$;

-- Whether a connector with this callback may be confirmed: its platform is switched on.
CREATE OR REPLACE FUNCTION access.callback_allowed(uri text)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT coalesce((SELECT p.enabled FROM access.platform p
    WHERE p.host = access.callback_platform(uri)), false)
$f$;

-- Confirms a pending connector session (ADR 126 C3, C6, C8, C1). The caller is the owner
-- of the session or an admin, both with a role now; the connector of an owner who is no
-- admin gets exactly the owner's role. Returns 'ok', 'unknown' (no such connector or
-- revoked), 'not_allowed', 'not_pending', 'expired' (pending longer than 1 hour),
-- 'wrong_code', 'revoked' (the fifth wrong code revoked it), 'platform' (callback not on
-- the allowed platforms) or 'unknown_role'.
CREATE OR REPLACE FUNCTION access.session_confirm(sid text, code text, new_role text,
  by_user text, by_principal text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
DECLARE
  s access.session%ROWTYPE;
  caller_role text := access.owner_role(by_principal);
  owners_role text;
BEGIN
  SELECT * INTO s FROM access.session
  WHERE id = sid AND kind = 'connector' AND revoked_at IS NULL FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'unknown';
  END IF;
  IF by_principal IS NULL OR caller_role IS NULL
    OR (by_principal IS DISTINCT FROM s.idp || ':' || s.subject
      AND caller_role IS DISTINCT FROM 'xomtra.Admin') THEN
    RETURN 'not_allowed';
  END IF;
  IF s.state IS DISTINCT FROM 'pending' THEN
    RETURN 'not_pending';
  END IF;
  IF s.created_at < now() - interval '1 hour' THEN
    RETURN 'expired';
  END IF;
  IF s.pairing_hash IS NULL OR code IS NULL OR code !~ '^[0-9]{6}$'
    OR s.pairing_hash IS DISTINCT FROM
      encode(sha256(convert_to(sid || ':' || code, 'UTF8')), 'hex') THEN
    UPDATE access.session
    SET pairing_failures = pairing_failures + 1,
      revoked_at = CASE WHEN pairing_failures + 1 >= 5 THEN now() END,
      revoked_by = CASE WHEN pairing_failures + 1 >= 5 THEN 'pairing code' END
    WHERE id = sid;
    RETURN CASE WHEN s.pairing_failures + 1 >= 5 THEN 'revoked' ELSE 'wrong_code' END;
  END IF;
  IF NOT access.callback_allowed(s.callback) THEN
    RETURN 'platform';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM access.role WHERE name = new_role AND deleted_at IS NULL)
  THEN
    RETURN 'unknown_role';
  END IF;
  -- An owner who is not an admin gets their own role only, whoever confirms (HLD 9: a
  -- later promotion of the owner adds nothing to the connector).
  owners_role := access.owner_role(s.idp || ':' || s.subject);
  IF owners_role IS NULL
    OR (owners_role IS DISTINCT FROM 'xomtra.Admin' AND new_role IS DISTINCT FROM owners_role)
  THEN
    RETURN 'not_allowed';
  END IF;
  UPDATE access.session
  SET state = 'confirmed', role = new_role, confirmed_at = now(),
    confirmed_by = left(by_user, 200), pairing_hash = NULL
  WHERE id = sid;
  RETURN 'ok';
END
$f$;

-- N274-3: the admin GUI's role keeps INSERT on access.session (its own sign-in sessions)
-- and UPDATE of revoked_at (revoking), both from 0001. Directly, it may insert only
-- admin sessions and never undo a revocation; connectors are created and confirmed only
-- through the functions above (which run as the owner of the table).
CREATE OR REPLACE FUNCTION access.session_guard()
RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  IF current_user = (SELECT r.rolname FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner
      WHERE c.oid = 'access.session'::regclass) THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'INSERT' AND NEW.kind IS DISTINCT FROM 'admin' THEN
    RAISE EXCEPTION 'only admin sessions may be inserted directly'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF TG_OP = 'UPDATE' AND OLD.revoked_at IS NOT NULL
    AND (NEW.revoked_at, NEW.revoked_by) IS DISTINCT FROM (OLD.revoked_at, OLD.revoked_by)
  THEN
    RAISE EXCEPTION 'a revocation cannot be changed' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END
$f$;
DROP TRIGGER IF EXISTS session_guard ON access.session;
CREATE TRIGGER session_guard BEFORE INSERT OR UPDATE ON access.session
  FOR EACH ROW EXECUTE FUNCTION access.session_guard();
REVOKE ALL ON FUNCTION access.session_guard() FROM PUBLIC;

REVOKE ALL ON FUNCTION access.callback_platform(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION access.callback_allowed(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION access.session_confirm(text, text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.callback_platform(text) TO ${audit_admin_user};
GRANT EXECUTE ON FUNCTION access.callback_allowed(text) TO ${audit_admin_user};
GRANT EXECUTE ON FUNCTION access.session_confirm(text, text, text, text, text)
  TO ${audit_admin_user};
