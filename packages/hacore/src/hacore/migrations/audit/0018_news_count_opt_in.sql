-- ADR 134 point 7A (ADR 075 variant B): the anonymous daily count mark of the news
-- request is opt-in. Only the administrator's own choice on the card News turns it on.
--
-- Before, no row meant "on" and the card showed the box ticked; saving the card for the
-- news switch alone stored that ticked box too. So no stored "on" is a choice: every
-- installation goes to off with this upgrade, also one with a row, and the row names the
-- upgrade as the author of the change. The news themselves stay as they were.
ALTER TABLE news.setting ALTER COLUMN news_count SET DEFAULT false;

-- The change goes to the audit log first, with the state it replaces (review of #332),
-- like a change on the card (admin:news_setting).
INSERT INTO audit.tool_call (ts, username, tool, arguments, decision, outcome)
SELECT now(), 'xomtra:upgrade', 'admin:news_setting',
  jsonb_build_object(
    'news', s.news, 'news_count', false, 'source', 'upgrade 0018 (ADR 134)',
    'before', jsonb_build_object(
      'news_count', s.news_count, 'changed_at', s.changed_at, 'changed_by', s.changed_by)),
  'allowed', 'ok'
FROM news.setting s
WHERE s.news_count;

UPDATE news.setting
SET news_count = false, changed_at = now(), changed_by = 'xomtra:upgrade 0018 (ADR 134)'
WHERE news_count;
