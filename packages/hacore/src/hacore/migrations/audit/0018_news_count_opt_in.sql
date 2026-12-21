-- ADR 134 point 7A (ADR 075 variant B): the anonymous daily count mark of the news
-- request is opt-in. Only the administrator's own choice on the card News turns it on.
--
-- Before, no row meant "on" and the card showed the box ticked; saving the card for the
-- news switch alone stored that ticked box too. So no stored "on" is a choice: every
-- installation goes to off with this upgrade, also one with a row, and the row names the
-- upgrade as the author of the change. The news themselves stay as they were.
ALTER TABLE news.setting ALTER COLUMN news_count SET DEFAULT false;

UPDATE news.setting
SET news_count = false, changed_at = now(), changed_by = 'xomtra:upgrade 0018 (ADR 134)'
WHERE news_count;
