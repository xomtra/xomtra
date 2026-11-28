-- Retention (ADR 040): only records older than AUDIT_RETENTION_DAYS (0 = keep all) can be
-- deleted, by a function owned by postgres. The MCP server calls it once a day; its role
-- still cannot delete or read anything else, so recent history cannot be erased.
-- A setting, not schema: applied on every run, after the migrations (ADR 101).
CREATE OR REPLACE FUNCTION audit.purge_expired() RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $b$
  WITH gone AS (
    DELETE FROM audit.tool_call
    WHERE ${audit_retention_days} > 0
      AND ts < now() - make_interval(days => ${audit_retention_days})
    RETURNING 1)
  SELECT count(*) FROM gone
$b$;
REVOKE ALL ON FUNCTION audit.purge_expired() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION audit.purge_expired() TO ${audit_user}, ${audit_admin_user};
