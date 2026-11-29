-- ADR 108 part 2: the time zone chosen in the admin GUI, the first source of all.
-- Names are IANA zones only: the files of Postgres' zone directory that are no zone
-- (localtime, posixrules, Factory, the posix/ and right/ trees) are refused everywhere.
CREATE OR REPLACE FUNCTION setup.time_zone_valid(tz text)
RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $f$
  SELECT tz IS NOT NULL AND char_length(tz) <= 64
    AND tz NOT IN ('localtime', 'posixrules', 'Factory')
    AND tz !~ '^(posix|right)/'
    AND EXISTS (SELECT FROM pg_timezone_names n WHERE n.name = tz)
$f$;

-- A choice of the admin GUI: a zone, or NULL to remove the choice (and the upgrade pin),
-- so that Home Assistant's time zone, else the OS's, applies again. True if recorded;
-- the same choice again records nothing.
CREATE OR REPLACE FUNCTION setup.time_zone_choose(tz text, by_whom text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  IF tz IS NOT NULL AND NOT setup.time_zone_valid(tz) THEN
    RAISE EXCEPTION 'not a time zone name';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('xomtra:time_zone'));
  IF (SELECT t.setting IS NOT DISTINCT FROM tz
        AND (tz IS NULL OR t.setting_source = 'admin') FROM setup.time_zone() t) THEN
    RETURN false;
  END IF;
  INSERT INTO setup.time_zone_change (kind, value, source, changed_by)
  VALUES ('setting', tz, 'admin', left(by_whom, 200));
  RETURN true;
END
$f$;

REVOKE ALL ON FUNCTION setup.time_zone_valid(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION setup.time_zone_choose(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION setup.time_zone_choose(text, text) TO ${audit_admin_user};
