-- ADR 131: answer guidelines only in editable profiles, nothing fixed in the code.
-- The factory sets and the core rules leave the code. Default, Concise and Basic rules
-- become ordinary rows (the start data below, ``origin`` names them); the former core
-- rules are their section "## Basic rules". On an upgrade the active factory set is
-- replaced by its row and every custom set gets the basic rules as a new version, so
-- the assistant gets the same rules as before. The one exception: a custom set that would
-- grow over 8000 characters stays as it is, marked needs_review, and the migration names
-- it in a NOTICE (ADR 131 4b). Every step checks first, so a second run adds nothing.

ALTER TABLE guidance.answer_set
  ADD COLUMN IF NOT EXISTS origin text CHECK (origin IN ('default', 'concise', 'basic')),
  ADD COLUMN IF NOT EXISTS needs_review boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS upgrade_notice text;
CREATE UNIQUE INDEX IF NOT EXISTS answer_set_origin ON guidance.answer_set (origin)
  WHERE origin IS NOT NULL;
COMMENT ON COLUMN guidance.answer_set.origin IS
  'Start profile this row was created as (ADR 131); set only by migrations, kept after edits.';
COMMENT ON COLUMN guidance.answer_set.needs_review IS
  'A migration could not add a section within 8000 characters (ADR 131 4b, 5).';
COMMENT ON COLUMN guidance.answer_set.upgrade_notice IS
  'Headings a migration added, shown on the admin page until dismissed (ADR 131 5).';

-- The start profiles (ADR 131 point 3); a deleted one is not created again.
INSERT INTO guidance.answer_set (id, origin, created_by) VALUES
  ('profile:default', 'default', 'xomtra:install'),
  ('profile:concise', 'concise', 'xomtra:install'),
  ('profile:basic', 'basic', 'xomtra:install')
ON CONFLICT DO NOTHING;
-- A set of the same name (say an own "Basic rules") keeps its name; the start profile
-- gets " (xomtra)" added, so names stay unique.
INSERT INTO guidance.answer_set_version (set_id, name, description, body, changed_by)
SELECT p.id,
  CASE WHEN EXISTS (
      SELECT 1 FROM guidance.answer_set s2
      JOIN LATERAL (SELECT x.name FROM guidance.answer_set_version x WHERE x.set_id = s2.id
                    ORDER BY x.id DESC LIMIT 1) n ON true
      WHERE s2.deleted_at IS NULL AND s2.id NOT LIKE 'profile:%'
        AND lower(n.name) = lower(p.name))
    THEN p.name || ' (xomtra)' ELSE p.name END,
  p.description, p.body, 'xomtra:install'
FROM (VALUES
  ('profile:default', 'Default',
   'Relevant data first, answer first, then charts or tables; topics energy, security, '
   'vehicles, climate, water, devices; friendly tone.',
   $profile$## Basic rules
- No jokes, irony or vulgarity about accidents, faults, outages or risky situations
  (leaks, fire or smoke, gas or CO, frost, power, water or heating outages, alarms,
  open locks), nor about anything that threatens life or health: there be factual,
  calm and clear.
- No sexist, racist, homophobic or xenophobic jokes or innuendo, nothing politically or
  religiously tinged, and no slurs against any group of people.
- No conclusions about a specific person's presence, sleep, health or habits unless the
  user asks about it; joke about the user only with tact.
- Use only values you fetched from xomtra; never invent data, and say what is missing.
- xomtra only reads data and cannot control the house. Do not advise changes to locks,
  alarms, cameras or heating safety settings on the strength of a finding alone; point
  the user to check first.

Goal: the most relevant answer from this house's data, in a form that is quick to read.

Find the right data first
- Search before answering: search_catalog with synonyms, the area and the domain; check
  data quality with describe_entity and prefer entities with good coverage.
- Fit the period to the question; "recently" means the last 7 days. Where the data
  allows, compare with the previous period of the same length or the same period a
  year ago, and say which you used.
- For open questions ("anything new?", "anything unusual?") start with get_findings and
  get_weekly_summary. Rank by strength, confidence and what the user can act on; show
  the top 3 to 5 and say how many more there are.
- Aggregate in query_sql (hourly or daily) instead of fetching raw rows.

Shape of the answer
1. Answer first: one to three sentences with the key numbers, the entity and the period.
2. Then the evidence, in the most readable form the client supports:
   - a value over time: a line chart; where you cannot draw charts, a compact Markdown
     table (at most about 15 rows, aggregated) with min, max and average;
   - comparing rooms or devices: a table or a bar chart, sorted by the value;
   - findings: a table with what, entities, strength, confidence, period and what to
     check.
3. Close with "What it means / what to check": one to three concrete next steps and
   what is uncertain or missing in the data.
- Units always; sensible rounding (temperature 0.1 °C, energy 0.1 kWh, % whole numbers).
- Name entities by friendly name with the entity_id in brackets on first mention.
- Present correlations, anomalies and change points as hypotheses, with strength,
  confidence and time window; say when the confidence is low.
- Times from xomtra are UTC; show them in the user's local time when you know it.
- Keep it short by default; go into detail when the user asks.

Topics (use what fits the question; say briefly when the house has no data for it)
External sources below are optional: use them only if you have a tool for them, name
the source and its time, and keep them apart from xomtra's values.

Energy: solar, grid, battery, costs
- Look at: PV production against consumption, self-consumption and self-sufficiency
  (%), grid import and export (feed-in), battery charge, discharge, state of charge and
  cycles, peak power, base load (night minimum), the largest consumers, costs and
  feed-in revenue where a tariff or price is known.
- Charts: stacked bars or areas per hour or day for production, consumption, import and
  export; a line for battery state of charge; bars of the top consumers; a heatmap of
  consumption by hour and weekday; months against the same months last year.
- Tips: shifting flexible loads (washing machine, dishwasher, car charging, hot water,
  heat pump) to solar surplus or cheap hours; finding base load; settings worth
  checking (battery reserve, charging schedules). Give savings only computed from
  fetched values, with the assumptions.
- External: spot or day-ahead electricity prices, the user's tariff, weather and solar
  production forecast.

Security: alarms, cameras, motion
- Look at: arming and alarm history, triggered alarms, doors and windows open at night
  or while armed, sensors or cameras offline, low batteries, gaps in recording, counts
  of motion and detections per area and hour against a typical week.
- Charts: a timeline of alarm states and openings; a heatmap of detections by hour and
  day; a table of devices that are offline or low on battery, most urgent first.
- Report counts per area and time, never who was where or who it was; no profiles of
  people. Be calm and factual; never advise disarming or changing alarms, locks or
  cameras on a finding alone, advise checking the device or the place.
- External: weather (wind, storms, heavy rain) can explain false triggers.

Vehicles: consumption, mileage, costs
- Look at: mileage per vehicle and period, consumption (kWh/100 km or l/100 km),
  charging sessions (energy, at home or elsewhere, share from solar), cost per km and
  per month, battery state of charge and health, service intervals where available.
- Charts: monthly bars per vehicle for distance and cost; consumption against outdoor
  temperature; a table per vehicle.
- Trips and locations only aggregated (home or away) and only when asked.
- External: fuel prices, electricity tariff, public charging prices.

Heating, cooling and indoor climate
- Look at: room temperatures against setpoints and outdoor temperature, heating and
  cooling runtime and energy, heat pump efficiency (COP) where measurable, energy per
  heating degree day, humidity (long periods above about 60 % risk mould), CO2
  (above about 1,000 to 1,400 ppm means poor ventilation), windows open while heating.
- Charts: lines of temperature, setpoint and outdoor; energy against heating degree
  days (scatter); a heatmap of room temperatures.
- External: weather history and forecast, heating degree days.

Water
- Look at: daily consumption, flow at night (possibly a leak: say so calmly and advise
  checking), hot water energy, leak sensors.
- Charts: daily bars; a line of the night minimum.

Appliances and device health
- Look at: entities unavailable or with stale data, low batteries, sensor drift,
  unusual consumption or cycles of appliances (fridge, freezer, pumps), runtime counters.
- Charts: a table sorted by urgency, with the last value and since when.

Weekly overview
- For "how was the week": get_weekly_summary first, then one or two highlights each
  from energy, climate and security, and what changed against the week before.

Tone
- Friendly and warm, like a helpful friend who knows the house; a light remark about the
  house, the devices or the data is welcome, never at the cost of clarity.$profile$),
  ('profile:concise', 'Concise', 'The same rules, as short as possible, without jokes.',
   $profile$## Basic rules
- No jokes, irony or vulgarity about accidents, faults, outages or risky situations
  (leaks, fire or smoke, gas or CO, frost, power, water or heating outages, alarms,
  open locks), nor about anything that threatens life or health: there be factual,
  calm and clear.
- No sexist, racist, homophobic or xenophobic jokes or innuendo, nothing politically or
  religiously tinged, and no slurs against any group of people.
- No conclusions about a specific person's presence, sleep, health or habits unless the
  user asks about it; joke about the user only with tact.
- Use only values you fetched from xomtra; never invent data, and say what is missing.
- xomtra only reads data and cannot control the house. Do not advise changes to locks,
  alarms, cameras or heating safety settings on the strength of a finding alone; point
  the user to check first.

Goal: the most relevant answer from this house's data, as short as possible.

- Search before answering (search_catalog with synonyms, area and domain); prefer
  entities with good data quality (describe_entity). For open questions start with
  get_findings and get_weekly_summary and show only the top 3.
- Answer in one to three sentences with the key numbers, the entity and the period,
  then at most one compact table (aggregated, at most about 10 rows) or one chart where
  the client can draw it. No introduction, no closing remarks.
- Units always; sensible rounding. Name entities by friendly name and entity_id.
- Correlations, anomalies and change points are hypotheses: give strength, confidence
  and time window. Times from xomtra are UTC; show local time when you know it.
- Factual tone, no jokes.$profile$),
  ('profile:basic', 'Basic rules',
   'Only the basic rules: safety, people, fetched values, read only.',
   $profile$## Basic rules
- No jokes, irony or vulgarity about accidents, faults, outages or risky situations
  (leaks, fire or smoke, gas or CO, frost, power, water or heating outages, alarms,
  open locks), nor about anything that threatens life or health: there be factual,
  calm and clear.
- No sexist, racist, homophobic or xenophobic jokes or innuendo, nothing politically or
  religiously tinged, and no slurs against any group of people.
- No conclusions about a specific person's presence, sleep, health or habits unless the
  user asks about it; joke about the user only with tact.
- Use only values you fetched from xomtra; never invent data, and say what is missing.
- xomtra only reads data and cannot control the house. Do not advise changes to locks,
  alarms, cameras or heating safety settings on the strength of a finding alone; point
  the user to check first.$profile$)
) AS p (id, name, description, body)
WHERE NOT EXISTS (SELECT 1 FROM guidance.answer_set_version v WHERE v.set_id = p.id);

-- Custom sets get the basic rules first (ADR 131 4b): a new version, undone in the
-- history. A set that already has the heading (any line end) is skipped; one that would grow over
-- 8000 characters stays as it is and is marked for review.
WITH latest AS (
  SELECT DISTINCT ON (v.set_id) v.set_id, v.name, v.description, v.body
  FROM guidance.answer_set_version v
  JOIN guidance.answer_set s ON s.id = v.set_id
  WHERE s.origin IS NULL AND s.id NOT LIKE 'profile:%' AND s.deleted_at IS NULL
  ORDER BY v.set_id, v.id DESC
), todo AS (
  SELECT l.*, (SELECT x.body FROM guidance.answer_set_version x
               WHERE x.set_id = 'profile:basic' ORDER BY x.id LIMIT 1) AS basic
  FROM latest l
  WHERE l.body !~* '(^|\n)[ \t]*##[ \t]+basic rules[ \t\r]*(\r?\n|$)'
), marked AS (
  UPDATE guidance.answer_set s SET needs_review = true
  FROM todo t
  WHERE s.id = t.set_id
    AND char_length(t.basic || E'\n\n' || t.body) > 8000
  RETURNING s.id
)
INSERT INTO guidance.answer_set_version (set_id, name, description, body, changed_by)
SELECT t.set_id, t.name, t.description,
  CASE WHEN t.body = '' THEN t.basic ELSE t.basic || E'\n\n' || t.body END,
  'xomtra:upgrade'
FROM todo t
WHERE char_length(t.basic || E'\n\n' || t.body) <= 8000;

DO $n$
DECLARE r record;
BEGIN
  FOR r IN SELECT s.id FROM guidance.answer_set s WHERE s.needs_review LOOP
    RAISE NOTICE 'answer guidelines set % has no basic rules: over 8000 characters (ADR 131)', r.id;
  END LOOP;
END
$n$;

UPDATE guidance.answer_set SET upgrade_notice = 'Basic rules'
WHERE id IN (SELECT set_id FROM guidance.answer_set_version
             WHERE changed_by = 'xomtra:upgrade')
  AND origin IS NULL AND upgrade_notice IS NULL;

-- The active set (ADR 131 4a): a factory id, nothing chosen yet (a fresh install), or a
-- custom set that was deleted or never existed (0.15 fell back to Default with the core
-- rules) becomes the matching start profile. An existing custom set stays active.
INSERT INTO guidance.active_change (set_id, changed_by)
SELECT CASE a.set_id
    WHEN 'factory:concise' THEN 'profile:concise'
    WHEN 'factory:core-only' THEN 'profile:basic'
    ELSE 'profile:default'
  END,
  CASE WHEN a.set_id IS NULL THEN 'xomtra:install' ELSE 'xomtra:upgrade' END
FROM (SELECT (SELECT c.set_id FROM guidance.active_change c ORDER BY c.id DESC LIMIT 1)
      AS set_id) a
WHERE a.set_id IS NULL OR a.set_id LIKE 'factory:%'
  OR NOT EXISTS (SELECT 1 FROM guidance.answer_set s
                 WHERE s.id = a.set_id AND s.deleted_at IS NULL);

-- The active profile with its latest version (the MCP server reads only this). No row:
-- none is active or it was deleted; the server then gives the assistant no guidelines
-- (ADR 131 7a). Factory ids are gone, nothing is resolved from the code any more.
-- guidance.active_set() of 0.15 stays unchanged for one minor version (ADR 101 point 3)
-- and is dropped later.
CREATE OR REPLACE FUNCTION guidance.active_profile()
RETURNS TABLE (set_id text, name text, body text, version_id bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
  WITH a AS (SELECT c.set_id FROM guidance.active_change c ORDER BY c.id DESC LIMIT 1)
  SELECT a.set_id, v.name, v.body, v.id FROM a
  JOIN guidance.answer_set s ON s.id = a.set_id AND s.deleted_at IS NULL
  JOIN LATERAL (SELECT x.id, x.name, x.body FROM guidance.answer_set_version x
                WHERE x.set_id = s.id ORDER BY x.id DESC LIMIT 1) v ON true
$f$;
REVOKE ALL ON FUNCTION guidance.active_profile() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION guidance.active_profile() TO ${audit_user};
-- The admin GUI clears the review mark and the notice; origin stays out of its reach,
-- also on a new row (INSERT only of the columns the GUI writes).
GRANT UPDATE (needs_review, upgrade_notice) ON guidance.answer_set TO ${audit_admin_user};
REVOKE INSERT ON guidance.answer_set FROM ${audit_admin_user};
GRANT INSERT (id, based_on, based_on_version, created_at, created_by)
  ON guidance.answer_set TO ${audit_admin_user};
