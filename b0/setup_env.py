"""Steps of the set-up: ``new`` writes the stand and the S3 identities (before the
services start), ``config`` the identities of an existing stand, ``roles`` creates roles and databases, ``grants`` opens the catalogs."""

from __future__ import annotations

import json
import sys

from b0lib import CTL, WORK, WRITER, Stand, catalogs_of, load_stand, new_stand, psql

TEMPLATE = "b0_template"

# Open to everybody by default and either dependent on foreign data (sizes, activity,
# counters of the whole server) or able to write in spite of a role without rights
# (large objects, messages in the WAL). Functions and views belong to one database, so the
# template is hardened before the databases are made from it.
HARDEN = r"""
DO $$ DECLARE f record; v record; BEGIN
  FOR f IN SELECT p.oid::regprocedure AS sig FROM pg_proc p
           WHERE pronamespace = 'pg_catalog'::regnamespace AND prokind = 'f'
             AND (proname LIKE 'lo\_%' OR proname IN ('loread', 'lowrite', 'age', 'mxid_age',
                              'pg_logical_emit_message', 'pg_lock_status', 'pg_prepared_xact',
                              'pg_notification_queue_usage', 'pg_xact_commit_timestamp',
                              'pg_xact_commit_timestamp_origin', 'pg_last_committed_xact',
                              'pg_get_multixact_members', 'pg_current_snapshot', 'pg_xact_status',
                              'pg_describe_object', 'pg_identify_object', 'pg_identify_object_as_address',
                              'has_database_privilege', 'pg_tablespace_databases',
                              'pg_database_collation_actual_version') -- they name or count foreign databases by number
               OR proname LIKE 'txid\_%' OR proname LIKE 'pg\_current\_xact\_id%'
               OR proname LIKE 'pg\_stat\_%' OR proname LIKE 'pg\_current\_wal\_%'
               OR proname LIKE 'pg\_last\_wal\_%' OR proname LIKE 'pg\_control\_%'
               OR proname IN ('pg_relation_size','pg_total_relation_size','pg_table_size',
                              'pg_indexes_size','pg_database_size','pg_tablespace_size'))
  LOOP EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', f.sig); END LOOP;
  FOR v IN SELECT c.relname FROM pg_class c WHERE relnamespace = 'pg_catalog'::regnamespace
             AND relkind = 'v' AND relname LIKE 'pg\_stat%' AND relname NOT LIKE 'pg\_stats%'
  LOOP EXECUTE format('REVOKE SELECT ON pg_catalog.%I FROM PUBLIC', v.relname); END LOOP;
END $$;
-- Shared by the whole server: names, number and rights of foreign databases and roles.
REVOKE SELECT ON pg_catalog.pg_locks, pg_catalog.pg_prepared_xacts, pg_catalog.pg_shdepend, pg_catalog.pg_database,
  pg_catalog.pg_db_role_setting, pg_catalog.pg_auth_members, pg_catalog.pg_shdescription, pg_catalog.pg_shseclabel,
  pg_catalog.pg_roles, pg_catalog.pg_user, pg_catalog.pg_group FROM PUBLIC;
-- Transaction numbers count the writes of the whole server. A right to a whole table includes
-- its hidden column xmin, so PUBLIC gets the system tables by columns, without these numbers.
DO $$ DECLARE t record; BEGIN
  FOR t IN SELECT c.oid::regclass AS name, string_agg(quote_ident(a.attname), ', ') AS cols
           FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
           WHERE c.relnamespace = 'pg_catalog'::regnamespace AND c.relkind = 'r'
             AND EXISTS (SELECT FROM aclexplode(c.relacl) x WHERE x.grantee = 0 AND x.privilege_type = 'SELECT')
             AND a.attname NOT IN ('relfrozenxid', 'relminmxid', 'reltuples', 'datfrozenxid', 'datminmxid',
                                   'attoptions') -- the version of a column is a position in the WAL
           GROUP BY c.oid
  LOOP EXECUTE format('REVOKE SELECT ON %s FROM PUBLIC', t.name);
       EXECUTE format('GRANT SELECT (%s) ON %s TO PUBLIC', t.cols, t.name); END LOOP;
END $$;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
"""


def s3_config(stand: Stand) -> None:
    s3 = stand["s3"]
    ids = [{
        "name": WRITER, "credentials": [{"accessKey": s3["admin_key"], "secretKey": s3["admin_secret"]}],
        "actions": ["Admin", "Read", "Write", "List", "Tagging"],
    }]
    for name, r in stand["roles"].items():
        ids.append({
            "name": name, "credentials": [{"accessKey": r["s3_key"], "secretKey": r["s3_secret"]}],
            "actions": [f"Read:{s3['bucket']}/lake/{c}/*" for c in r["sets"]],
        })
    path = WORK / "s3.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps({"identities": ids}))
    (WORK / "pg_password").write_text(stand["postgres"]["admin_password"])


def roles(stand: Stand) -> None:
    psql(stand, f"CREATE ROLE {WRITER} LOGIN PASSWORD '{stand['writer']['pg_password']}'")
    for name, r in stand["roles"].items():
        psql(stand, f"CREATE ROLE {name} LOGIN PASSWORD '{r['pg_password']}';"
                    f"ALTER ROLE {name} SET default_transaction_read_only = on;")
    psql(stand, f"CREATE DATABASE {TEMPLATE};")
    psql(stand, HARDEN, db=TEMPLATE)
    for db in (TEMPLATE, "postgres", "template1"):
        psql(stand, f"REVOKE ALL ON DATABASE {db} FROM PUBLIC;")
    for db in [CTL, *(s["database"] for s in stand["sets"].values())]:
        psql(stand, f"CREATE DATABASE {db} TEMPLATE {TEMPLATE} OWNER {WRITER};")
        psql(stand, f"REVOKE ALL ON DATABASE {db} FROM PUBLIC;")
        psql(stand, f"CREATE SCHEMA lake AUTHORIZATION {WRITER};", db=db)


# By columns for the same reason: xmin of a row is a number of the whole server. The postgres
# extension names its columns and reads tables in ranges of ctid.
GRANT_COLUMNS = """
DO $$ DECLARE t record; BEGIN
  FOR t IN SELECT c.oid::regclass AS name, string_agg(quote_ident(a.attname), ', ') AS cols
           FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
           WHERE c.relnamespace = '%s'::regnamespace AND c.relkind = 'r' GROUP BY c.oid
  LOOP EXECUTE format('GRANT SELECT (%%s, ctid) ON %%s TO %s', t.cols, t.name); END LOOP;
END $$;
"""


def grants(stand: Stand) -> None:
    """After DuckLake created its tables, and again after a change of the format."""
    for name in stand["roles"]:
        for c in catalogs_of(stand, name):
            s = stand["sets"][c]
            psql(stand, f"GRANT CONNECT ON DATABASE {s['database']} TO {name};")
            psql(stand, f"GRANT USAGE ON SCHEMA {s['schema']} TO {name};" + GRANT_COLUMNS % (s["schema"], name),
                 db=s["database"])


if __name__ == "__main__":
    if sys.argv[1] == "new":
        s3_config(new_stand())
    else:
        {"config": s3_config, "roles": roles, "grants": grants}[sys.argv[1]](load_stand())
