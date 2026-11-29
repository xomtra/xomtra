-- Effective time zone (ADR 108). The time zone of the bound Home Assistant instance
-- (``/api/config``), written by the ingest and the admin GUI at the instance check; the
-- time zone chosen in the admin GUI and every change of the effective one in an
-- append-only log. Every service reads through setup.time_zone() (the MCP server may do
-- nothing else here); only the ingest and the admin GUI record.
ALTER TABLE setup.ha_instance ADD COLUMN IF NOT EXISTS time_zone text
  CHECK (char_length(time_zone) <= 64);

CREATE TABLE IF NOT EXISTS setup.time_zone_change (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  -- setting: chosen in the admin GUI (value NULL = choice removed) or the upgrade pin;
  -- effective: the time zone the services use changed.
  kind       text NOT NULL CHECK (kind IN ('setting', 'effective')),
  value      text CHECK (char_length(value) <= 64),
  source     text NOT NULL CHECK (source IN ('admin', 'upgrade', 'env', 'ha', 'os', 'fallback')),
  changed_at timestamptz NOT NULL DEFAULT now(),
  changed_by text CHECK (char_length(changed_by) <= 200)
);
CREATE INDEX IF NOT EXISTS time_zone_change_kind ON setup.time_zone_change (kind, id);

-- Installations from before ADR 108 keep their behaviour: the first start of the ingest
-- decides once (setup.time_zone_upgrade) whether UTC is pinned.
CREATE TABLE IF NOT EXISTS setup.time_zone_upgrade_pending (one boolean PRIMARY KEY DEFAULT true CHECK (one));
INSERT INTO setup.time_zone_upgrade_pending
  SELECT true WHERE EXISTS (SELECT FROM setup.ha_instance)
    OR EXISTS (SELECT FROM setup.ha_connection_change)
  ON CONFLICT DO NOTHING;

-- The stored values: the latest choice of the admin GUI and Home Assistant's time zone.
CREATE OR REPLACE FUNCTION setup.time_zone()
RETURNS TABLE (setting text, setting_source text, ha text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT s.value, s.source, i.time_zone
  FROM (SELECT 1) one
  LEFT JOIN LATERAL (SELECT c.value, c.source FROM setup.time_zone_change c
                     WHERE c.kind = 'setting' ORDER BY c.id DESC LIMIT 1) s ON true
  LEFT JOIN setup.ha_instance i ON i.released_at IS NULL
$f$;

-- Home Assistant's time zone seen at a check of the bound instance (already validated).
CREATE OR REPLACE FUNCTION setup.ha_instance_time_zone(inst uuid, tz text)
RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH done AS (
    UPDATE setup.ha_instance i SET time_zone = left(tz, 64)
    WHERE i.id = inst AND i.released_at IS NULL AND tz IS NOT NULL
      AND i.time_zone IS DISTINCT FROM left(tz, 64)
    RETURNING 1)
  SELECT EXISTS (SELECT FROM done)
$f$;

-- The effective time zone, recorded when it differs from the last record.
CREATE OR REPLACE FUNCTION setup.time_zone_effective(tz text, src text, by_whom text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  IF src NOT IN ('admin', 'env', 'ha', 'os', 'fallback') THEN
    RAISE EXCEPTION 'source % is not allowed here', src;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('xomtra:time_zone'));
  IF EXISTS (SELECT FROM (SELECT c.value, c.source FROM setup.time_zone_change c
             WHERE c.kind = 'effective' ORDER BY c.id DESC LIMIT 1) last
             WHERE last.value = left(tz, 64) AND last.source = src) THEN
    RETURN false;
  END IF;
  INSERT INTO setup.time_zone_change (kind, value, source, changed_by)
  VALUES ('effective', left(tz, 64), src, left(by_whom, 200));
  RETURN true;
END
$f$;

-- Once after the upgrade: the first caller consumes the marker and pins UTC if asked
-- (a compose installation without XOMTRA_TIMEZONE); true if pinned.
CREATE OR REPLACE FUNCTION setup.time_zone_upgrade(keep_utc boolean, by_whom text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  DELETE FROM setup.time_zone_upgrade_pending;
  IF NOT FOUND OR NOT keep_utc
     OR EXISTS (SELECT FROM setup.time_zone_change c WHERE c.kind = 'setting') THEN
    RETURN false;
  END IF;
  INSERT INTO setup.time_zone_change (kind, value, source, changed_by)
  VALUES ('setting', 'UTC', 'upgrade', left(by_whom, 200));
  RETURN true;
END
$f$;

REVOKE ALL ON FUNCTION setup.time_zone() FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.ha_instance_time_zone(uuid, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.time_zone_effective(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.time_zone_upgrade(boolean, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION setup.time_zone() TO ${audit_admin_user}, ${audit_user}, ${ops_user};
GRANT EXECUTE ON FUNCTION setup.ha_instance_time_zone(uuid, text), setup.time_zone_effective(text, text, text), setup.time_zone_upgrade(boolean, text) TO ${audit_admin_user}, ${ops_user};
-- The admin GUI reads the log and records a choice (PR 2 of ADR 108).
GRANT SELECT, INSERT ON setup.time_zone_change TO ${audit_admin_user};
