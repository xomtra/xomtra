-- ADR 165 part C point 11: an administrator confirms that the number of findings of one
-- nightly run, at most a tenth of the usual one, is right. The admin GUI only adds rows
-- (no UPDATE, no DELETE: the history stays); a run can be confirmed once. The ingest
-- (ops role) may only call analysis.current_drop_acknowledgements() and takes the counts
-- from its own history in the lake, never from here.
CREATE TABLE IF NOT EXISTS analysis.drop_acknowledgement (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  finding_type    text NOT NULL,
  slot            text NOT NULL,
  layer           integer NOT NULL,
  run_at          timestamptz NOT NULL,
  window_days     integer NOT NULL,
  accepted        integer NOT NULL,
  reference       double precision NOT NULL,
  reason          text,
  acknowledged_at timestamptz NOT NULL DEFAULT now(),
  acknowledged_by text,
  UNIQUE (finding_type, slot, layer, run_at)
);
CREATE OR REPLACE FUNCTION analysis.current_drop_acknowledgements()
RETURNS TABLE (finding_type text, slot text, layer integer, run_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  SELECT a.finding_type, a.slot, a.layer, max(a.run_at)
  FROM analysis.drop_acknowledgement a
  GROUP BY a.finding_type, a.slot, a.layer
$f$;
REVOKE ALL ON FUNCTION analysis.current_drop_acknowledgements() FROM PUBLIC;
GRANT SELECT, INSERT ON analysis.drop_acknowledgement TO ${audit_admin_user};
GRANT EXECUTE ON FUNCTION analysis.current_drop_acknowledgements() TO ${ops_user};
