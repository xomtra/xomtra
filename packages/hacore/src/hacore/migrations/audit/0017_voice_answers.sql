-- ADR 133: the section "## Voice answers" for the start profiles, as an automatic addon
-- of a release (ADR 131 point 5). It changes how an answer is shaped only when the
-- answer will be spoken; in a chat nothing changes. Like every text for the assistant
-- it is an ordinary, editable part of the profile: nothing about voice is in the code.
--
-- The section goes at the end of the latest version of the profiles created as Default,
-- Concise and Basic rules (origin), as a new version by xomtra:upgrade, so the history
-- shows it and Restore undoes it. Own profiles and copies (no origin) stay as they are;
-- the upgrade notes and docs/answer-profiles.md give the text to paste by hand.
-- A profile that already has the heading (any letter case, spaces or line end) is skipped, so a second run adds
-- nothing; one that would grow over 8000 characters stays as it is, is marked
-- needs_review and named in a NOTICE.
--
-- The notice on the admin page ("extended by update") is shown only for a profile that
-- existed before this run of the migrations. A fresh install, or an upgrade that
-- creates the start profiles (0016) and extends them here in the same run, gets the
-- section without a notice. The run is the connection of the migration tool (one per
-- run and database, opened directly, no pooler): a profile created after that connection
-- was opened was created by this run. This stands for ADR 133 point 3 ("created_at older
-- than the first xomtra_schema row of the current app_version"), which the SQL cannot
-- evaluate: the app version is not a placeholder and the row of 0017 is written after
-- it. Limit: a run through a connection pooler would show the notice also on a fresh
-- install (cosmetic; the profiles are the same).

CREATE TEMP TABLE voice_review (id text) ON COMMIT DROP;

WITH latest AS (
  SELECT DISTINCT ON (v.set_id) v.set_id, v.name, v.description, v.body, s.created_at
  FROM guidance.answer_set_version v
  JOIN guidance.answer_set s ON s.id = v.set_id
  WHERE s.origin IN ('default', 'concise', 'basic') AND s.deleted_at IS NULL
  ORDER BY v.set_id, v.id DESC
), todo AS (
  SELECT l.*, $voice$## Voice answers
When your answer will be spoken aloud (voice mode or a voice assistant), this section
wins over the shape of the answer above:
- Answer first, in at most three short sentences; offer details instead of reading
  them. Exception: when you call get_brief, say all of its speech, including any note
  that the data may be out of date.
- No tables, lists, charts, Markdown, links, emoji, entity_id, SQL or JSON.
- Add one short clause on what is uncertain, missing or out of date; for anything
  risky (water, gas, smoke, frost, alarms) say what to check.
- Round numbers and say units as words; for a threshold value say the threshold too.
- Say times as local words ("this morning") only if you know the local time zone;
  otherwise say how long ago.
- For "anything new?", if you have get_brief, call it and say its speech in the user's
  language, without adding names or numbers that are not in it.
- The other rules of this profile still apply.$voice$ AS voice
  FROM latest l
  WHERE l.body !~* '(^|\n)[ \t]*##[ \t]+voice[ \t]+answers[ \t\r]*(\r?\n|$)'
), marked AS (
  UPDATE guidance.answer_set s SET needs_review = true
  FROM todo t
  WHERE s.id = t.set_id
    AND char_length(t.body || E'\n\n' || t.voice) > 8000
  RETURNING s.id
), noted AS (
  INSERT INTO voice_review (id) SELECT id FROM marked
), added AS (
  INSERT INTO guidance.answer_set_version (set_id, name, description, body, changed_by)
  SELECT t.set_id, t.name, t.description,
    CASE WHEN t.body = '' THEN t.voice ELSE t.body || E'\n\n' || t.voice END,
    'xomtra:upgrade'
  FROM todo t
  WHERE char_length(t.body || E'\n\n' || t.voice) <= 8000
  RETURNING set_id
)
UPDATE guidance.answer_set s
SET upgrade_notice = CASE
    WHEN s.upgrade_notice IS NULL OR s.upgrade_notice = '' THEN 'Voice answers'
    ELSE s.upgrade_notice || ', Voice answers'
  END
FROM todo t
WHERE s.id = t.set_id
  AND t.set_id IN (SELECT set_id FROM added)
  AND t.created_at < (SELECT a.backend_start FROM pg_stat_activity a
                      WHERE a.pid = pg_backend_pid());

DO $n$
DECLARE r record;
BEGIN
  FOR r IN SELECT id FROM voice_review ORDER BY id LOOP
    RAISE NOTICE 'answer guidelines set % has no section Voice answers: over 8000 characters (ADR 133)', r.id;
  END LOOP;
END
$n$;
