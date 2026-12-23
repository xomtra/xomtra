-- ADR 135 point 7: one rule for the start profiles, as an automatic addon of a release
-- (ADR 131 point 5). MCP results carry a top-level data_freshness when the data the
-- answer rests on may be out of date; the field is data, and this rule tells the
-- assistant to say so. Like every text for the assistant it is an ordinary, editable
-- part of the profile.
--
-- The rule goes into the section "## Basic rules" of the latest version of the profiles
-- created as Default, Concise and Basic rules (origin), after the last line of its first
-- paragraph (the list of rules), as a new version by xomtra:upgrade. Own profiles and
-- copies (no origin) stay as they are; the upgrade notes and docs/answer-profiles.md give
-- the text to paste by hand. A profile that already mentions data_freshness is skipped,
-- so a second run adds nothing. A profile without the heading "## Basic rules" (renamed
-- or deleted by its owner) or one that would grow over 8000 characters stays as it is,
-- is marked needs_review and named in a NOTICE.
--
-- The notice on the admin page ("extended by update") follows 0017: only for a profile
-- that existed before the connection of this run of the migrations was opened.

CREATE TEMP TABLE freshness_review (id text, why text) ON COMMIT DROP;

DO $m$
DECLARE
  rule constant text := $rule$- If the top-level data_freshness of a result has status stale, say in one short
  sentence which data may be out of date and since when; if unknown, say that it could
  not be checked.$rule$;
  run_start constant timestamptz := (SELECT a.backend_start FROM pg_stat_activity a
                                     WHERE a.pid = pg_backend_pid());
  r record;
  head int;
  stop int;
  text_at int;
  body text;
BEGIN
  FOR r IN
    SELECT DISTINCT ON (v.set_id) v.set_id, v.name, v.description, v.body, s.created_at
    FROM guidance.answer_set_version v
    JOIN guidance.answer_set s ON s.id = v.set_id
    WHERE s.origin IN ('default', 'concise', 'basic') AND s.deleted_at IS NULL
    ORDER BY v.set_id, v.id DESC
  LOOP
    CONTINUE WHEN position('data_freshness' IN lower(r.body)) > 0;
    -- The end of the heading line, then the first blank line or heading after it.
    head := regexp_instr(r.body, '(^|\n)[ \t]*##[ \t]+basic[ \t]+rules[ \t\r]*(\r?\n|$)',
                         1, 1, 1, 'i');
    IF head = 0 THEN
      UPDATE guidance.answer_set SET needs_review = true WHERE id = r.set_id;
      INSERT INTO freshness_review VALUES (r.set_id, 'no section Basic rules');
      CONTINUE;
    END IF;
    -- The first line with text after the heading: another heading (any level, # to
    -- ######) means an empty section, the rule goes right under the heading line.
    -- Otherwise the section ends at the first blank line or heading after that text.
    text_at := regexp_instr(r.body, '[^ \t\r\n]', head);
    IF text_at = 0 THEN
      stop := 0;
    ELSIF substr(r.body, text_at) ~ '^#{1,6}[ \t]' THEN
      stop := greatest(head - 1, 1);
    ELSE
      stop := regexp_instr(r.body, '\r?\n[ \t\r]*(\n|[ \t]*#{1,6}[ \t])', text_at);
    END IF;
    IF stop = 0 THEN
      body := rtrim(r.body, E' \t\r\n') || E'\n' || rule;
    ELSE
      body := rtrim(substr(r.body, 1, stop - 1), E' \t\r\n') || E'\n' || rule
              || substr(r.body, stop);
    END IF;
    IF char_length(body) > 8000 THEN
      UPDATE guidance.answer_set SET needs_review = true WHERE id = r.set_id;
      INSERT INTO freshness_review VALUES (r.set_id, 'over 8000 characters');
      CONTINUE;
    END IF;
    INSERT INTO guidance.answer_set_version (set_id, name, description, body, changed_by)
    VALUES (r.set_id, r.name, r.description, body, 'xomtra:upgrade');
    IF r.created_at < run_start THEN
      UPDATE guidance.answer_set
      SET upgrade_notice = CASE
          WHEN upgrade_notice IS NULL OR upgrade_notice = '' THEN 'Data freshness'
          ELSE upgrade_notice || ', Data freshness'
        END
      WHERE id = r.set_id;
    END IF;
  END LOOP;
  FOR r IN SELECT id, why FROM freshness_review ORDER BY id LOOP
    RAISE NOTICE 'answer guidelines set % has no rule on data_freshness: % (ADR 135)',
      r.id, r.why;
  END LOOP;
END
$m$;
