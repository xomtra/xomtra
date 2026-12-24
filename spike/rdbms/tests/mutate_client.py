"""Seeded faults of the database connector: does a test see each?

    uv run python -m spike.rdbms.tests.mutate_client

Ends with 1 when a fault survives or no longer applies.
"""

from spike.commvault.tests.mutate_connector import main

CODE = "spike/rdbms/client.py"
TESTS = ["spike/rdbms/tests/test_client_negative.py", "spike/rdbms/tests/test_client.py"]
FAULTS = [
    ("HOST.fullmatch(host)", "HOST.match(host)"),
    ("if not (name and user and password):", "if False:"),
    ('if "=" in name or "://" in name:', "if False:"),
    ('if "=" in name or "://" in name:', 'if "=" in name:'),
    ('if "=" in name or "://" in name:', 'if "://" in name:'),
    ('"sslmode": "verify-full"', '"sslmode": "require"'),
    ('"sslmode": "verify-full"', '"sslmode": "verify-ca"'),
    ('"sslmode": "verify-full"', '"sslmode": "prefer"'),
    ('            "sslrootcert": str(ca_file.absolute()),\n', ""),
    ('"require_auth": "scram-sha-256"', '"require_auth": "scram-sha-256,md5"'),
    ('"require_auth": "scram-sha-256"', '"require_auth": "scram-sha-256,password"'),
    ('"require_auth": "scram-sha-256"', '"require_auth": "scram-sha-256,none"'),
    ('"hostaddr": ""', '"hostaddr": None'),
    ("-c row_security=off", "-c row_security=on"),
    ('return "Database(...)"', 'return f"Database({self._settings})"'),
    ("NAME.fullmatch(schema)", "NAME.match(schema)"),
    ("NAME.fullmatch(table)", "NAME.match(table)"),
    ("readonly=True", "readonly=False"),
    ("r.rolcreaterole OR ", ""),
    ("r.rolcreatedb OR ", ""),
    (" OR r.rolreplication", ""),
    ("'pg_monitor')", "'pg_monitor', 'pg_write_server_files')"),
    ("'pg_monitor')", "'pg_monitor', 'pg_execute_server_program')"),
    ("r.oid, 'MEMBER'", "r.oid, 'USAGE'"),
    (
        "pg_has_role(current_user, r.oid, 'MEMBER')",
        "pg_has_role(current_user, r.oid, 'MEMBER') AND r.rolname = current_user",
    ),
    ("'r', 'p', 'v', 'f'", "'r', 'p', 'v'"),
    ("'r', 'p', 'v', 'f'", "'r', 'p', 'f'"),
    ("'r', 'p', 'v', 'f'", "'r', 'v', 'f'"),
    ("'DELETE, TRUNCATE, TRIGGER'", "'DELETE, TRUNCATE'"),
    ("'DELETE, TRUNCATE, TRIGGER'", "'DELETE, TRIGGER'"),
    ("'DELETE, TRUNCATE, TRIGGER'", "'TRUNCATE, TRIGGER'"),
    ("'INSERT, UPDATE'", "'INSERT'"),
    ("'INSERT, UPDATE'", "'UPDATE'"),
    ("has_any_column_privilege", "has_table_privilege"),
    ("if cursor.fetchone() != (False,):", "if False:"),
    ("if len(offered) > self._limits.columns:", "if False:"),
    ("dataset.check_columns(offered)", "pass"),
    (", dataset.unknown(offered))", ", ())"),
    ("if c.loaded]", "]"),
    ("if len(rows) > self._limits.rows or size", "if size"),
    (" or size > self._limits.pull_bytes", ""),
    ("if len(seen) != len(rows):", "if False:"),
    (
        "row = dataset.clean(dict(zip(names, values, strict=True)))",
        "row = dict(zip(names, values, strict=True))",
    ),
    ("        if not column.loaded:\n            continue\n", ""),
    ("if kind not in ALLOWED[column.type]:", "if False:"),
    ('TEXTS | {"enum"}', 'TEXTS | {"enum", "json", "jsonb", "ARRAY", "bytea"}'),
    ('"left({}, {})"', '"left({}, {} - 1)"'),
    ('if kind == "inet" else', 'if kind == "none" else'),
    ("            line.shutdown(socket.SHUT_RDWR)\n", "            pass\n"),
    ("                con.close()\n", "                pass\n"),
    ("({error.pgcode or 'no code'})", "({error})"),
    ('return "no connection (address, certificate, account or time)"', "return str(error)"),
    (
        'raise SourceError(f"{dataset.name}: {problem}")',
        'raise SourceError(f"{dataset.name}: {problem} {self._settings}")',
    ),
    (
        "            problem = reason(error, con is None, late.is_set())",
        "            raise SourceError(reason(error, con is None, late.is_set())) from error",
    ),
    ("not a type that gives {column.type}", "not {column.type} but {kind}"),
    ("pg_monitor'))", "pg_monitor', 'pg_create_subscription'))"),
    ("pg_monitor'))", "pg_monitor', 'pg_signal_backend'))"),
    ("pg_monitor'))", "pg_monitor', 'pg_read_server_files'))"),
    ("'pg_read_all_data',\n", "\n"),
    (", 'pg_monitor'", ""),
    ("AND o.deptype = 'o'", "AND o.deptype = 'x'"),
    ("o.refobjid = r.oid", "o.refobjid = current_user::regrole"),
    ("d.oid, 'CREATE')", "d.oid, 'CREATE') AND d.datname = current_database()"),
    ("d.oid, 'CREATE')", "d.oid, 'CREATE') AND false"),
    ("n.oid, 'CREATE')", "n.oid, 'CREATE') AND false"),
    ("s.oid, 'UPDATE')", "s.oid, 'UPDATE') AND false"),
    ("AND t.typtype = 'e'", "AND t.typtype IN ('e', 'c')"),
    ('if any("\\0" in text or not is_unicode(text) for', 'if any("\\0" in text for'),
    ('if any("\\0" in text or not is_unicode(text) for', "if any(not is_unicode(text) for"),
    ("texts = (name, user, password, str(ca_file))", "texts = (name, user, str(ca_file))"),
    ("texts = (name, user, password, str(ca_file))", "texts = (password, str(ca_file))"),
    ("if min(vars(self._limits).values()) <= 0:", "if self._limits.connect_seconds <= 0:"),
    ("if min(vars(self._limits).values()) <= 0:", "if min(vars(self._limits).values()) < 0:"),
    ("str(ca_file.absolute())", "str(ca_file)"),
    ("if exact != row[name]:", "if False:"),
    (" and kind not in INTEGERS", ""),
]

if __name__ == "__main__":
    raise SystemExit(main([(CODE, old, new) for old, new in FAULTS], TESTS))
