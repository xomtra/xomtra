-- News channel (ADR 075 §10): the two switches of the admin GUI. Effective is
-- "configuration AND admin": XOMTRA_NEWS=false (or the add-on option) turns the channel
-- off whatever this row says; this row can only turn it off further. No row = both on
-- (the documented default). Only the admin role reads and writes it; the MCP server and
-- the worker still get nothing on the schema.
CREATE TABLE IF NOT EXISTS news.setting (
  id         smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  news       boolean NOT NULL DEFAULT true,
  news_count boolean NOT NULL DEFAULT true,
  changed_at timestamptz NOT NULL DEFAULT now(),
  changed_by text CHECK (char_length(changed_by) <= 200)
);

GRANT SELECT, INSERT, UPDATE ON news.setting TO ${audit_admin_user};
