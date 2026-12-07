-- ADR 126 E, O14 (RM-043 PR 3a): the callback hosts whose OAuth connectors may be
-- confirmed. Any host may register (O10); a connector from a host that is not enabled
-- here cannot be confirmed. Exact host names only (no subdomains, no wildcards);
-- 'loopback' stands for the callbacks http://127.0.0.1 and http://[::1] (local apps),
-- off by default. Removing a host stops new confirmations; existing access stays.
-- Only the admin GUI role reads it until the confirmation flow needs more (PR 3b, 4a).
CREATE TABLE IF NOT EXISTS access.platform (
  host       text PRIMARY KEY CHECK (
    host = 'loopback'
    OR (length(host) <= 253
      AND host ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$'
      AND host !~ '\.[0-9][^.]*$')  -- no IPs or numeric hosts (0x7f.0x1)
  ),
  enabled    boolean NOT NULL DEFAULT true,
  changed_at timestamptz NOT NULL DEFAULT now(),
  changed_by text
);
INSERT INTO access.platform (host, enabled, changed_by) VALUES
  ('claude.ai', true, 'xomtra'),
  ('claude.com', true, 'xomtra'),
  ('grok.com', true, 'xomtra'),
  ('chatgpt.com', true, 'xomtra'),
  ('deepseek.com', true, 'xomtra'),
  ('loopback', false, 'xomtra')
ON CONFLICT (host) DO NOTHING;
GRANT SELECT ON access.platform TO ${audit_admin_user};

-- Adds a host or switches it on or off. Returns 'ok' or 'invalid' (not a host name).
CREATE OR REPLACE FUNCTION access.set_platform(h text, on_ boolean, by_user text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  INSERT INTO access.platform AS p (host, enabled, changed_at, changed_by)
  VALUES (h, on_, now(), left(by_user, 200))
  ON CONFLICT (host) DO UPDATE SET enabled = EXCLUDED.enabled, changed_at = now(),
    changed_by = EXCLUDED.changed_by;
  RETURN 'ok';
EXCEPTION WHEN check_violation OR not_null_violation THEN
  RETURN 'invalid';
END
$f$;

-- Removes a host. 'loopback' stays (it can only be switched off). Returns 'ok',
-- 'unknown' or 'fixed'.
CREATE OR REPLACE FUNCTION access.remove_platform(h text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  IF h = 'loopback' THEN
    RETURN 'fixed';
  END IF;
  DELETE FROM access.platform WHERE host = h;
  RETURN CASE WHEN FOUND THEN 'ok' ELSE 'unknown' END;
END
$f$;

-- Whether a connector whose callback goes to this host may be confirmed (exact match;
-- 127.0.0.1 and [::1] are the entry 'loopback'). It takes the bare host only: the
-- caller (PR 3b) checks the scheme, and allows loopback only for http:// callbacks.
CREATE OR REPLACE FUNCTION access.platform_allowed(h text)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT coalesce((
    SELECT p.enabled FROM access.platform p
    WHERE p.host = CASE WHEN h IN ('127.0.0.1', '[::1]', '::1') THEN 'loopback'
                       WHEN h = 'loopback' THEN NULL ELSE h END
  ), false)
$f$;

REVOKE ALL ON FUNCTION access.set_platform(text, boolean, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION access.remove_platform(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION access.platform_allowed(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.set_platform(text, boolean, text) TO ${audit_admin_user};
GRANT EXECUTE ON FUNCTION access.remove_platform(text) TO ${audit_admin_user};
GRANT EXECUTE ON FUNCTION access.platform_allowed(text) TO ${audit_admin_user};
