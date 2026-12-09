-- ADR 126 E (RM-043 PR 4b-2): a pending connector ends after 1 hour (limits table). Until
-- now it was only refused as 'expired' at confirmation and kept its pairing hash
-- (review of #274, L7). The MCP server calls this at most once a minute: every pending
-- connector older than 1 hour is revoked, and no revoked connector keeps a pairing hash.

CREATE OR REPLACE FUNCTION access.pending_expire()
RETURNS integer
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH ended AS (
    UPDATE access.session
    SET revoked_at = coalesce(revoked_at, now()),
      revoked_by = coalesce(revoked_by, 'pending expired'),
      pairing_hash = NULL
    WHERE kind = 'connector'
      AND ((state = 'pending' AND revoked_at IS NULL
          AND created_at < now() - interval '1 hour')
        OR (revoked_at IS NOT NULL AND pairing_hash IS NOT NULL))
    RETURNING (revoked_by = 'pending expired' AND revoked_at = now()) AS expired_now
  )
  SELECT count(*) FILTER (WHERE expired_now)::integer FROM ended
$f$;
REVOKE ALL ON FUNCTION access.pending_expire() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.pending_expire() TO ${audit_user};

-- Revoked connectors from before this migration drop their pairing hash now.
UPDATE access.session SET pairing_hash = NULL
WHERE kind = 'connector' AND revoked_at IS NOT NULL AND pairing_hash IS NOT NULL;
