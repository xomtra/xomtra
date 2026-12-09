-- ADR 126 O16 (RM-043 PR 4a-3b): a personal token works from the internet too, so the
-- page MCP tokens shows the address of its last use next to the time. The MCP server
-- passes the client address it sees; NULL (no request, unknown) keeps the last one.

ALTER TABLE access.token ADD COLUMN IF NOT EXISTS last_ip inet;

-- As in 0009, with the client address: a use from another address is recorded at once
-- (not after five minutes), so a leaked token used elsewhere shows up on the page.
CREATE OR REPLACE FUNCTION access.verify_token(digest bytea, client_ip inet)
RETURNS TABLE (id text, owner text, description text, role text, created_at timestamptz,
  created_by text, expires_at timestamptz, revoked_at timestamptz, revoked_by text,
  last_used_at timestamptz, user_principal text, effective_role text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH touched AS (
    UPDATE access.token t
    SET last_used_at = CASE
        WHEN t.last_used_at IS NULL OR t.last_used_at < now() - interval '5 minutes'
          OR (client_ip IS NOT NULL AND t.last_ip IS DISTINCT FROM client_ip) THEN now()
        ELSE t.last_used_at END,
      last_ip = coalesce(client_ip, t.last_ip)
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

-- The one-argument function stays for an older MCP server during a rolling upgrade.
REVOKE ALL ON FUNCTION access.verify_token(bytea, inet) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.verify_token(bytea, inet) TO ${audit_user};

-- Only verify_token writes the last use (N296-2): the admin role issues tokens unused,
-- so its INSERT covers the issued columns and no longer last_ip or last_used_at.
REVOKE INSERT ON access.token FROM ${audit_admin_user};
GRANT INSERT (id, token_hash, owner, description, role, created_by, expires_at, user_principal)
  ON access.token TO ${audit_admin_user};
