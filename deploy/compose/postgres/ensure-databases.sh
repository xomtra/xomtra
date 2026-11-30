#!/bin/sh
# Idempotently creates the roles and databases of xomtra (runs on every `up`, so that
# existing installations get databases added by newer versions). Passwords are kept in
# sync with the secrets. Tables, functions and grants are not here: they are versioned
# migrations (hacore.migrations, `xomtra-migrate`, ADR 101), which run right after this.
set -eu
: "${PGHOST:?}" "${PGPASSWORD:?}"
: "${DUCKLAKE_DB:?}" "${DUCKLAKE_USER:?}" "${DUCKLAKE_PASSWORD:?}" "${DUCKLAKE_READER_PASSWORD:?}"
DUCKLAKE_READER_USER=${DUCKLAKE_READER_USER:-ducklake_reader}
: "${OPS_USER:?}" "${OPS_PASSWORD:?}" "${DAGSTER_DB:?}" "${SQLMESH_DB:?}"
: "${AUDIT_DB:?}" "${AUDIT_USER:?}" "${AUDIT_PASSWORD:?}"
: "${AUDIT_ADMIN_USER:?}" "${AUDIT_ADMIN_PASSWORD:?}"

ensure() { # role password database...
  role=$1 pwd=$2
  shift 2
  psql -v ON_ERROR_STOP=1 -U postgres -d postgres -v usr="$role" -v pwd="$pwd" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN', :'usr')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'usr') \gexec
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L', :'usr', :'pwd') \gexec
SQL
  for db in "$@"; do
    psql -v ON_ERROR_STOP=1 -U postgres -d postgres -v usr="$role" -v db="$db" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'usr')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db') \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db') \gexec
SQL
  done
}

ensure "$DUCKLAKE_USER" "$DUCKLAKE_PASSWORD" "$DUCKLAKE_DB"
# DuckLake retries a commit when another writer took its snapshot id (the stream and the
# jobs write at the same time), and Postgres would log every retry as an ERROR
# ("duplicate key ... ducklake_snapshot_pkey"). Errors of the catalog reach the services
# as exceptions and are logged there, so the server log keeps only FATAL for it.
psql -v ON_ERROR_STOP=1 -U postgres -d postgres -v db="$DUCKLAKE_DB" <<'SQL'
SELECT format('ALTER DATABASE %I SET log_min_messages = %L', :'db', 'fatal') \gexec
SQL
# The MCP server reads the lake with a role that may only SELECT the catalog (ADR 107
# point 2), also the tables a newer DuckLake adds (default privileges of the owner).
ensure "$DUCKLAKE_READER_USER" "$DUCKLAKE_READER_PASSWORD"
psql -v ON_ERROR_STOP=1 -U postgres -d "$DUCKLAKE_DB" -v r="$DUCKLAKE_READER_USER" \
  -v o="$DUCKLAKE_USER" <<'SQL'
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'r') \gexec
-- Postgres 15+ gives PUBLIC no CREATE on public; explicit for any server version.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
-- Any role may create large objects; neither DuckLake nor xomtra uses them, so the
-- reader cannot store data in the catalog's database this way either.
REVOKE EXECUTE ON FUNCTION lo_from_bytea(oid, bytea), lo_creat(integer), lo_create(oid)
  FROM PUBLIC;
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'r') \gexec
SELECT format('GRANT SELECT ON ALL TABLES IN SCHEMA public TO %I', :'r') \gexec
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT ON TABLES TO %I',
              :'o', :'r') \gexec
SQL
# Every role may connect to "postgres" and "template1" by default (PUBLIC) and read the
# names of roles and databases there; the services never use them (migrations run as
# the superuser).
psql -v ON_ERROR_STOP=1 -U postgres -d postgres <<'SQL'
REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
REVOKE CONNECT ON DATABASE template1 FROM PUBLIC;
SQL
# OPS_DB: runs and cursors of the built-in worker (lite edition, ADR 050).
ensure "$OPS_USER" "$OPS_PASSWORD" "$DAGSTER_DB" "$SQLMESH_DB" "${OPS_DB:-ops}"

# Audit of MCP tool calls (ADR 040): the database belongs to postgres; what the roles may
# do there is granted by the migrations of the component audit.
ensure "$AUDIT_USER" "$AUDIT_PASSWORD"
# The admin GUI reads the audit and records its own page views (SELECT + INSERT).
ensure "$AUDIT_ADMIN_USER" "$AUDIT_ADMIN_PASSWORD"
psql -v ON_ERROR_STOP=1 -U postgres -d postgres -v db="$AUDIT_DB" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER postgres', :'db')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db') \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db') \gexec
SQL
echo "Postgres roles and databases are in place."
