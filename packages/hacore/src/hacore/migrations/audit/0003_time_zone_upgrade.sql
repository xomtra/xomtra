-- ADR 108, upgrade: installations from before ADR 108 keep their behaviour. The first
-- start of the ingest decides once (setup.time_zone_upgrade) whether UTC is pinned: a
-- compose installation without XOMTRA_TIMEZONE ran on UTC. The pin ranks below
-- XOMTRA_TIMEZONE and above Home Assistant; the admin GUI can remove it (part 2).
CREATE TABLE IF NOT EXISTS setup.time_zone_upgrade_pending (one boolean PRIMARY KEY DEFAULT true CHECK (one));
INSERT INTO setup.time_zone_upgrade_pending
  SELECT true WHERE EXISTS (SELECT FROM setup.ha_instance)
    OR EXISTS (SELECT FROM setup.ha_connection_change)
    OR EXISTS (SELECT FROM audit.tool_call)  -- 0.10: Home Assistant only in .env
  ON CONFLICT DO NOTHING;

-- As in 0002, but no Home Assistant time zone until the ingest has decided, so no reader
-- leaves UTC before the pin is in place.
CREATE OR REPLACE FUNCTION setup.time_zone()
RETURNS TABLE (setting text, setting_source text, ha text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT s.value, s.source, CASE WHEN NOT EXISTS (SELECT FROM setup.data_reset r
      WHERE r.finished_at IS NULL) AND NOT EXISTS (SELECT FROM setup.ha_instance_conflict c
      WHERE c.instance_id = i.id AND c.seen_at > coalesce(i.checked_at, i.bound_at))
      AND NOT EXISTS (SELECT FROM setup.time_zone_upgrade_pending)
    THEN i.time_zone END
  FROM (SELECT 1) one
  LEFT JOIN LATERAL (SELECT c.value, c.source FROM setup.time_zone_change c
                     WHERE c.kind = 'setting' ORDER BY c.id DESC LIMIT 1) s ON true
  LEFT JOIN setup.ha_instance i ON i.released_at IS NULL
$f$;

-- The first caller consumes the marker and pins UTC if keep_utc is true; true if pinned.
-- The pin is the only choice the ingest can make, always UTC with the source upgrade.
CREATE OR REPLACE FUNCTION setup.time_zone_upgrade(keep_utc boolean, by_whom text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  PERFORM pg_advisory_xact_lock(hashtext('xomtra:time_zone'));
  DELETE FROM setup.time_zone_upgrade_pending;
  IF NOT FOUND OR keep_utc IS NOT TRUE
     OR EXISTS (SELECT FROM setup.time_zone_change c WHERE c.kind = 'setting') THEN
    RETURN false;
  END IF;
  INSERT INTO setup.time_zone_change (kind, value, source, changed_by)
  VALUES ('setting', 'UTC', 'upgrade', left(by_whom, 200));
  RETURN true;
END
$f$;

-- As in 0002, and the source upgrade while the pin is the current setting.
CREATE OR REPLACE FUNCTION setup.time_zone_effective(tz text, src text, by_whom text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  IF src IS NULL OR src NOT IN ('admin', 'env', 'ha', 'os', 'fallback', 'upgrade')
     OR (src = 'upgrade' AND (SELECT t.setting_source FROM setup.time_zone() t)
         IS DISTINCT FROM 'upgrade') THEN
    RAISE EXCEPTION 'source % is not allowed here', src;
  END IF;
  IF NOT setup.time_zone_valid(tz) THEN
    RAISE EXCEPTION 'not a time zone name';
  END IF;
  IF src IN ('admin', 'ha', 'upgrade') AND (tz IS DISTINCT FROM (SELECT CASE src WHEN 'ha'
       THEN t.ha ELSE t.setting END FROM setup.time_zone() t)
     OR (src = 'admin' AND (SELECT t.setting_source FROM setup.time_zone() t)
         IS DISTINCT FROM 'admin')) THEN
    RAISE EXCEPTION 'source % does not hold this time zone', src;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('xomtra:time_zone'));
  IF EXISTS (SELECT FROM (SELECT c.value, c.source FROM setup.time_zone_change c
             WHERE c.kind = 'effective' ORDER BY c.id DESC LIMIT 1) last
             WHERE last.value = tz AND last.source = src) THEN
    RETURN false;
  END IF;
  INSERT INTO setup.time_zone_change (kind, value, source, changed_by)
  VALUES ('effective', tz, src, left(by_whom, 200));
  RETURN true;
END
$f$;

REVOKE ALL ON setup.time_zone_upgrade_pending FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.time_zone_upgrade(boolean, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.time_zone_effective(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.time_zone() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION setup.time_zone() TO ${audit_admin_user}, ${audit_user}, ${ops_user};
GRANT EXECUTE ON FUNCTION setup.time_zone_upgrade(boolean, text),
  setup.time_zone_effective(text, text, text) TO ${ops_user};
