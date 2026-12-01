-- Narrower privileges of the MCP server's role on the access list (ADR 098).
--
-- The MCP server records who signs in to the Claude connector (the admin sees who
-- waits) through its own functions. Whether an HA user is an HA administrator and
-- whether they are active come from the admin GUI (its sign-in and HA's user directory,
-- access.ha_directory_sync()); the role of an Entra user from xomtra's admins and the
-- first sign-in to the admin GUI. The MCP server keeps only what it needs: a first
-- record, the name and the time, and it may lower but not raise the admin flag.

-- An HA user signs in to the Claude connector. A new row takes HA's admin flag of that
-- sign-in; an existing row keeps its activity, and its admin flag can only go down.
-- Returns the role, NULL for an inactive user.
CREATE OR REPLACE FUNCTION access.ha_user_seen_connector(user_id text, user_name text,
  admin boolean)
RETURNS text
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  INSERT INTO access.ha_user AS u (ha_user_id, name, is_admin, last_seen_at)
  VALUES (user_id, left(user_name, 200), coalesce(admin, false), now())
  ON CONFLICT (ha_user_id) DO UPDATE SET name = EXCLUDED.name,
    is_admin = u.is_admin AND coalesce(admin, false),
    last_seen_at = CASE
      WHEN u.last_seen_at IS NULL OR u.last_seen_at < now() - interval '5 minutes' THEN now()
      ELSE u.last_seen_at END
  RETURNING CASE WHEN u.is_active THEN u.role END
$f$;

-- role_seeded: false only for a row the connector recorded before the user's first
-- sign-in to the admin GUI (rows from before keep their seed: true).
ALTER TABLE access.entra_user ADD COLUMN IF NOT EXISTS role_seeded boolean NOT NULL
  DEFAULT true;

-- An Entra user signs in to the Claude connector. A new row has no role yet: the first
-- role comes from the app role of the first sign-in to the admin GUI, or from an admin.
CREATE OR REPLACE FUNCTION access.entra_user_seen_connector(p text, user_name text,
  user_login text)
RETURNS text
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  INSERT INTO access.entra_user AS u (principal, name, username, last_seen_at, role_seeded)
  VALUES (p, left(coalesce(user_name, ''), 200), left(user_login, 200), now(), false)
  ON CONFLICT (principal) DO UPDATE SET name = EXCLUDED.name, username = EXCLUDED.username,
    last_seen_at = CASE
      WHEN u.last_seen_at IS NULL OR u.last_seen_at < now() - interval '5 minutes' THEN now()
      ELSE u.last_seen_at END
  RETURNING CASE WHEN u.is_active THEN u.role END
$f$;

-- The admin GUI's sign-in of an Entra user: a new row, or a row the connector recorded
-- whose role no admin has set yet, takes the app role as its first role; afterwards
-- only xomtra changes it.
CREATE OR REPLACE FUNCTION access.entra_user_seen(p text, user_name text, user_login text,
  app_role text)
RETURNS text
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  INSERT INTO access.entra_user AS u (principal, name, username, role, last_seen_at)
  VALUES (p, left(coalesce(user_name, ''), 200), left(user_login, 200),
    CASE WHEN app_role IN ('xomtra.Admin', 'xomtra.Reader') THEN app_role END, now())
  ON CONFLICT (principal) DO UPDATE SET name = EXCLUDED.name, username = EXCLUDED.username,
    role = CASE WHEN NOT u.role_seeded AND u.changed_at IS NULL THEN EXCLUDED.role
      ELSE u.role END,
    role_seeded = true,
    last_seen_at = CASE
      WHEN u.last_seen_at IS NULL OR u.last_seen_at < now() - interval '5 minutes' THEN now()
      ELSE u.last_seen_at END
  RETURNING CASE WHEN u.is_active THEN u.role END
$f$;

REVOKE ALL ON FUNCTION access.ha_user_seen_connector(text, text, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION access.entra_user_seen_connector(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.ha_user_seen_connector(text, text, boolean) TO ${audit_user};
GRANT EXECUTE ON FUNCTION access.entra_user_seen_connector(text, text, text) TO ${audit_user};
-- The functions that set the admin flag, the activity and the first role: admin GUI only.
REVOKE EXECUTE ON FUNCTION access.ha_user_seen(text, text, boolean) FROM ${audit_user};
REVOKE EXECUTE ON FUNCTION access.entra_user_seen(text, text, text, text) FROM ${audit_user};
