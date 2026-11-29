-- Effective time zone (ADR 108). The time zone of the bound Home Assistant instance
-- (``/api/config``), written by the ingest and the admin GUI at the instance check; the
-- time zone chosen in the admin GUI and every change of the effective one in an
-- append-only log. Every service reads through setup.time_zone() (the MCP server may do
-- nothing else here). Home Assistant's time zone is stored by the ingest and the admin
-- GUI (both check the instance); only the ingest records the effective time zone. Every
-- name is checked against Postgres' time zone database as well (defense in depth).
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

-- True if tz is a time zone name Postgres knows (an IANA name, at most 64 characters).
CREATE OR REPLACE FUNCTION setup.time_zone_valid(tz text)
RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $f$
  SELECT tz IS NOT NULL AND char_length(tz) <= 64
    AND EXISTS (SELECT FROM pg_timezone_names n WHERE n.name = tz)
$f$;

-- Home Assistant's time zone seen at a check of the bound instance; another value than
-- a time zone name is ignored.
CREATE OR REPLACE FUNCTION setup.ha_instance_time_zone(inst uuid, tz text)
RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH done AS (
    UPDATE setup.ha_instance i SET time_zone = tz
    WHERE i.id = inst AND i.released_at IS NULL AND setup.time_zone_valid(tz)
      AND i.time_zone IS DISTINCT FROM tz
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
  IF NOT setup.time_zone_valid(tz) THEN
    RAISE EXCEPTION 'not a time zone name';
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

REVOKE ALL ON FUNCTION setup.time_zone_valid(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.time_zone() FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.ha_instance_time_zone(uuid, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.time_zone_effective(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION setup.time_zone() TO ${audit_admin_user}, ${audit_user}, ${ops_user};
GRANT EXECUTE ON FUNCTION setup.time_zone_valid(text) TO ${audit_admin_user};
GRANT EXECUTE ON FUNCTION setup.ha_instance_time_zone(uuid, text) TO ${audit_admin_user}, ${ops_user};
GRANT EXECUTE ON FUNCTION setup.time_zone_effective(text, text, text) TO ${ops_user};
-- No role writes setup.time_zone_change directly: a choice of the admin GUI will go
-- through a validating function (part 2 of ADR 108), like the effective time zone.
