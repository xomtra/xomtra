-- ADR 126 A2 (RM-043 PR 2b): Entra only says who a user is. A new Entra user gets no
-- role from the app roles any more (no seeding); every role, xomtra.Admin included, is
-- given on the page Users. Existing roles stay as they are.
-- app_role stays in the signature for older admin GUIs during an upgrade; it is ignored.
CREATE OR REPLACE FUNCTION access.entra_user_seen(p text, user_name text, user_login text,
  app_role text)
RETURNS text
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  INSERT INTO access.entra_user AS u (principal, name, username, role, last_seen_at)
  VALUES (p, left(coalesce(user_name, ''), 200), left(user_login, 200), NULL, now())
  ON CONFLICT (principal) DO UPDATE SET name = EXCLUDED.name, username = EXCLUDED.username,
    role_seeded = true,
    last_seen_at = CASE
      WHEN u.last_seen_at IS NULL OR u.last_seen_at < now() - interval '5 minutes' THEN now()
      ELSE u.last_seen_at END
  RETURNING CASE WHEN u.is_active THEN u.role END
$f$;

-- The role of an Entra user, only through here: the last active xomtra.Admin keeps the
-- role (also against two admins demoting each other at the same time: one lock for
-- every change). by_principal is the admin who changes it, checked under the same lock
-- (review of #268, L1); a missing one is refused (fail-closed). 'setup:one-time-code'
-- (the setup link, whose code the admin GUI checks) may only make an admin, never take
-- a role away. Returns 'ok', 'unknown', 'unknown_role' (not a role of access.role, L2),
-- 'not_admin' or 'last_admin'.
CREATE OR REPLACE FUNCTION access.set_entra_user_role(p text, new_role text, by_user text,
  by_principal text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
DECLARE
  current_role_ text;
  active boolean;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtext('access.entra_user.admins'));
  -- Under REPEATABLE READ or SERIALIZABLE the snapshot predates the lock: locking the
  -- active admins' rows fails with a serialization error if another change has
  -- committed since, so the checks below never read a stale admin (N268-2).
  PERFORM 1 FROM access.entra_user
  WHERE role = 'xomtra.Admin' AND is_active OR principal IN (p, by_principal)
  FOR UPDATE;
  IF by_principal = 'setup:one-time-code' THEN
    IF new_role IS DISTINCT FROM 'xomtra.Admin' THEN
      RETURN 'not_admin';
    END IF;
  ELSIF by_principal IS NULL
    OR access.principal_role(by_principal) IS DISTINCT FROM 'xomtra.Admin' THEN
    RETURN 'not_admin';
  END IF;
  SELECT role, is_active INTO current_role_, active
  FROM access.entra_user WHERE principal = p FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'unknown';
  END IF;
  IF current_role_ = 'xomtra.Admin' AND active
    AND new_role IS DISTINCT FROM 'xomtra.Admin'
    AND NOT EXISTS (
      SELECT 1 FROM access.entra_user
      WHERE role = 'xomtra.Admin' AND is_active AND principal <> p
    ) THEN
    RETURN 'last_admin';
  END IF;
  IF new_role IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM access.role WHERE name = new_role AND deleted_at IS NULL
  ) THEN
    RETURN 'unknown_role';
  END IF;
  UPDATE access.entra_user
  SET role = new_role, changed_at = now(), changed_by = left(by_user, 200)
  WHERE principal = p;
  RETURN 'ok';
END
$f$;
REVOKE ALL ON FUNCTION access.set_entra_user_role(text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.set_entra_user_role(text, text, text, text)
  TO ${audit_admin_user};
-- No other way to a role or the activity of an Entra user (no direct UPDATE).
REVOKE UPDATE ON access.entra_user FROM ${audit_admin_user};

-- A listing stamps the directory's age only if it is a non-empty array of entries with
-- a string id and both flags as booleans (review of #264, N268-3); anything else
-- changes nothing.
CREATE OR REPLACE FUNCTION access.ha_directory_sync(users jsonb)
RETURNS integer
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH valid AS (
    SELECT jsonb_typeof(users) = 'array' AND jsonb_array_length(users) > 0
      AND NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(users) AS x
        WHERE jsonb_typeof(x) <> 'object' OR jsonb_typeof(x -> 'id') IS DISTINCT FROM 'string'
          OR jsonb_typeof(x -> 'is_active') IS DISTINCT FROM 'boolean'
          OR jsonb_typeof(x -> 'is_admin') IS DISTINCT FROM 'boolean'
      ) AS ok
    WHERE jsonb_typeof(users) = 'array'
  ), listed AS (
    SELECT x ->> 'id' AS id, coalesce((x ->> 'is_active')::boolean, true) AS is_active,
      coalesce((x ->> 'is_admin')::boolean, false) AS is_admin
    FROM valid, jsonb_array_elements(
      CASE WHEN jsonb_typeof(users) = 'array' THEN users ELSE '[]'::jsonb END) AS x
    WHERE valid.ok
  ), stamp AS (
    UPDATE access.ha_directory SET listed_at = now()
    WHERE (SELECT ok FROM valid)
    RETURNING 1
  ), changed AS (
    UPDATE access.ha_user u
    SET is_active = coalesce(l.is_active, false),
      is_admin = coalesce(l.is_admin, u.is_admin),
      directory_at = now()
    FROM access.ha_user u2 LEFT JOIN listed l ON l.id = u2.ha_user_id
    WHERE u.ha_user_id = u2.ha_user_id AND (SELECT ok FROM valid)
    RETURNING 1
  )
  SELECT count(*)::integer FROM changed
$f$;

-- The end of tokens without an owner (0009) goes to the audit log (review of #268):
-- once for every such token at this upgrade, and at every later insert of one.
INSERT INTO audit.tool_call (ts, tool, arguments, decision, outcome)
SELECT now(), 'access:token_without_owner',
  jsonb_build_object('token', t.id, 'expires_at', t.expires_at, 'source', 'upgrade'),
  'allowed', 'ok'
FROM access.token t
WHERE t.user_principal IS NULL AND t.revoked_at IS NULL
  AND NOT EXISTS (
    SELECT 1 FROM audit.tool_call a
    WHERE a.tool = 'access:token_without_owner' AND a.arguments ->> 'token' = t.id
  );

CREATE OR REPLACE FUNCTION access.token_without_owner_audit()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  INSERT INTO audit.tool_call (ts, tool, arguments, decision, outcome)
  VALUES (now(), 'access:token_without_owner',
    jsonb_build_object('token', NEW.id, 'expires_at', NEW.expires_at, 'source', 'insert'),
    'allowed', 'ok');
  RETURN NULL;
END
$f$;
REVOKE ALL ON FUNCTION access.token_without_owner_audit() FROM PUBLIC;
DROP TRIGGER IF EXISTS token_without_owner_audit ON access.token;
CREATE TRIGGER token_without_owner_audit AFTER INSERT ON access.token
  FOR EACH ROW WHEN (NEW.user_principal IS NULL)
  EXECUTE FUNCTION access.token_without_owner_audit();
