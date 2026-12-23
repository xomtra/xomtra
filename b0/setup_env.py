"""Steps of the set-up: ``new`` writes the stand and the S3 identities (before the
services start), ``config`` the identities of an existing stand, ``roles`` creates roles and databases, ``grants`` opens the catalogs."""

from __future__ import annotations

import json
import sys

from b0lib import CTL, WORK, WRITER, Stand, catalogs_of, load_stand, new_stand, psql

TEMPLATE = "b0_template"

# Readable by everybody by default and dependent on foreign data (sizes, activity).
HARDEN = r"""
DO $$ DECLARE f record; v record; BEGIN
  FOR f IN SELECT p.oid::regprocedure AS sig FROM pg_proc p
           WHERE pronamespace = 'pg_catalog'::regnamespace AND prokind = 'f'
             AND (proname LIKE 'pg\_stat\_%' OR proname LIKE 'pg\_current\_wal\_%'
               OR proname LIKE 'pg\_last\_wal\_%' OR proname LIKE 'pg\_control\_%'
               OR proname IN ('pg_relation_size','pg_total_relation_size','pg_table_size',
                              'pg_indexes_size','pg_database_size','pg_tablespace_size'))
  LOOP EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', f.sig); END LOOP;
  FOR v IN SELECT c.relname FROM pg_class c WHERE relnamespace = 'pg_catalog'::regnamespace
             AND relkind = 'v' AND relname LIKE 'pg\_stat%' AND relname NOT LIKE 'pg\_stats%'
  LOOP EXECUTE format('REVOKE SELECT ON pg_catalog.%I FROM PUBLIC', v.relname); END LOOP;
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
    psql(stand, "REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;")
    psql(stand, "REVOKE CONNECT ON DATABASE template1 FROM PUBLIC;")
    for db in [CTL, *(s["database"] for s in stand["sets"].values())]:
        psql(stand, f"CREATE DATABASE {db} TEMPLATE {TEMPLATE} OWNER {WRITER};")
        psql(stand, f"REVOKE ALL ON DATABASE {db} FROM PUBLIC;")
        psql(stand, f"CREATE SCHEMA lake AUTHORIZATION {WRITER};", db=db)


def grants(stand: Stand) -> None:
    """After DuckLake created its tables, and again after a change of the format."""
    for name in stand["roles"]:
        for c in catalogs_of(stand, name):
            s = stand["sets"][c]
            psql(stand, f"GRANT CONNECT ON DATABASE {s['database']} TO {name};")
            psql(stand, f"GRANT USAGE ON SCHEMA {s['schema']} TO {name};"
                        f"GRANT SELECT ON ALL TABLES IN SCHEMA {s['schema']} TO {name};", db=s["database"])


if __name__ == "__main__":
    if sys.argv[1] == "new":
        s3_config(new_stand())
    else:
        {"config": s3_config, "roles": roles, "grants": grants}[sys.argv[1]](load_stand())
