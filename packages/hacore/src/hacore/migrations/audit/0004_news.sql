-- News channel (ADR 075): the last verified news file and what the installation remembers
-- to refuse an older or frozen one. Only the admin GUI downloads, stores and shows news;
-- the MCP server and the worker get no privilege on the schema (not even USAGE), so
-- nothing from the channel can reach a model (ADR 075 §6, ADR 090).
CREATE SCHEMA IF NOT EXISTS news AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA news FROM PUBLIC;

-- Highest accepted seq and the digest of that file, per signing key (rollback, §3).
CREATE TABLE IF NOT EXISTS news.key_state (
  key_name   text PRIMARY KEY CHECK (key_name IN ('k1', 'k2')),
  max_seq    bigint NOT NULL CHECK (max_seq > 0),
  sha256     text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  updated_at timestamptz NOT NULL DEFAULT now()
);
-- The rollback marker only grows, also against the admin role's own UPDATE: a lower
-- seq, or the same seq with another digest, is refused.
CREATE OR REPLACE FUNCTION news.key_state_grows() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  IF NEW.key_name <> OLD.key_name OR NEW.max_seq < OLD.max_seq
     OR (NEW.max_seq = OLD.max_seq AND NEW.sha256 <> OLD.sha256) THEN
    RAISE EXCEPTION 'news.key_state may only grow';
  END IF;
  RETURN NEW;
END
$f$;
DROP TRIGGER IF EXISTS key_state_grows ON news.key_state;
CREATE TRIGGER key_state_grows BEFORE UPDATE ON news.key_state
  FOR EACH ROW EXECUTE FUNCTION news.key_state_grows();
REVOKE ALL ON FUNCTION news.key_state_grows() FROM PUBLIC;
-- Revoked keys, for good: the admin role may only add a row.
CREATE TABLE IF NOT EXISTS news.revoked_key (
  key_name   text PRIMARY KEY CHECK (key_name IN ('k1', 'k2')),
  seq        bigint NOT NULL,
  revoked_at timestamptz NOT NULL DEFAULT now()
);
-- One row: the schedule (§8) and the result of the last attempt, never the content of a
-- refused file.
CREATE TABLE IF NOT EXISTS news.feed_state (
  id              smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  first_due       timestamptz NOT NULL,
  done_day        date,
  counted_day     date,
  failures        smallint NOT NULL DEFAULT 0,
  failure_day     date,
  retry_at        timestamptz,
  last_attempt_at timestamptz,
  last_result     text CHECK (char_length(last_result) <= 80),
  last_success_at timestamptz,
  key_name        text,
  seq             bigint,
  issued          timestamptz,
  expires         timestamptz,
  latest          jsonb NOT NULL DEFAULT '{}'
);
-- The items of the last verified file, as verified Markdown (rendering happens when
-- shown, §5).
CREATE TABLE IF NOT EXISTS news.item (
  id          text PRIMARY KEY CHECK (id ~ '^[a-z0-9-]{1,64}$'),
  severity    text NOT NULL CHECK (severity IN ('info', 'update', 'security')),
  editions    text[] NOT NULL,
  versions    text NOT NULL CHECK (char_length(versions) <= 200),
  published   timestamptz NOT NULL,
  expires     timestamptz NOT NULL,
  title       jsonb NOT NULL,
  -- 5 languages of 4000 characters of up to 4 bytes, with room for the JSON.
  body_md     jsonb NOT NULL CHECK (pg_column_size(body_md) <= 131072),
  received_at timestamptz NOT NULL DEFAULT now()
);

GRANT USAGE ON SCHEMA news TO ${audit_admin_user};
GRANT SELECT, INSERT, UPDATE ON news.key_state, news.feed_state TO ${audit_admin_user};
GRANT SELECT, INSERT ON news.revoked_key TO ${audit_admin_user};
GRANT SELECT, INSERT, DELETE ON news.item TO ${audit_admin_user};
