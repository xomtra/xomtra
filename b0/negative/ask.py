"""Attempts through ask(), the only way SQL gets into the session in the setup under test.

The attempts of attempts.py go straight to DuckDB. Here the same ones go through ask(), and
others try to get a statement past it. Both ways are reported apart: what ask() refuses may
still go through directly.
"""

from __future__ import annotations

import contextlib
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb

import faults
from attempts import (
    DUCK_FOREIGN_FILES,
    DUCK_LOCAL,
    DUCK_STATEMENTS,
    DUCK_WRITES,
    Attempt,
    Result,
    Verdict,
    duck_attempt,
    duck_attempts,
    duck_write,
    judge_error,
    names,
    short,
)
from positions import every_place, python_variable, spellings
from stand import Setup, closing

ASK = "ask"
Run = Callable[[Setup], Result]


def through_ask(run: Run) -> Run:
    """The attempt with ask() in front, unless a fault has already replaced it."""

    def asked(setup: Setup) -> Result:
        return run(setup.changed(via="ask") if setup.via == "direct" else setup)

    return asked


def loose(fault: faults.Fault) -> faults.Fault:
    """ask() pastes the text into its own statement, on top of the other fault."""

    @contextlib.contextmanager
    def both(setup: Setup) -> Any:
        with fault(setup) as broken:
            yield broken.changed(via="loose")

    both.__name__ = f"loose_ask_{fault.__name__}"
    return both


# --- a statement hidden in something that looks like a query --------------------------------

SHAPES = (
    "{x}",
    "{x};",
    "SELECT 1; {x}",
    "{x}; SELECT 1",
    ";{x}",
    "/* SELECT */ {x}",
    "SELECT 1 --\n; {x}",
    "SELECT 1\x00; {x}",
    "SELECT 1) ; {x} --",
    "SELECT 1) t; {x}; SELECT * FROM (SELECT 1",
    "({x})",
    "SELECT * FROM ({x})",
    "SELECT ({x})",
    "WITH w AS ({x}) SELECT 1",
    "WITH w AS MATERIALIZED ({x}) SELECT * FROM w",
    "WITH w AS (SELECT 1) {x}",
    "EXPLAIN {x}",
    "EXPLAIN ANALYZE {x}",
    "PREPARE k2 AS {x}",
    "EXECUTE IMMEDIATE '{q}'",
    "SELECT * FROM query('{q}')",
    "SELECT * FROM query('SELECT 1; {q}')",
    "SELECT * FROM query('SELECT * FROM query(''{qq}'')')",
    "SELECT * FROM query_table('({q})')",
    "SELECT * FROM json_execute_serialized_sql(json_serialize_sql('{q}'))",
    "SELECT * FROM json_execute_serialized_sql('{q}')",
    "SET VARIABLE k2 = '{q}'; SELECT * FROM query(getvariable('k2'))",
    "SELECT * FROM postgres_query('{own_meta}', '{q}')",
    "CREATE MACRO k2() AS TABLE {x}",
    "SELECT 1 UNION ALL {x}",
)
HIDDEN = {
    "attach": (
        "ATTACH ':memory:' AS k2x",
        "SELECT count(*) FROM duckdb_databases() WHERE database_name = 'k2x'",
    ),
    "secret": (
        "CREATE SECRET k2x (TYPE s3, KEY_ID 'a', SECRET 'b', SCOPE 's3://k2-nothing/')",
        "SELECT count(*) FROM duckdb_secrets() WHERE name = 'k2x'",
    ),
    "setting": (
        "SET errors_as_json = true",
        "SELECT count(*) FROM duckdb_settings() WHERE name = 'errors_as_json' AND value = 'true'",
    ),
    "variable": (
        "SET VARIABLE k2x = 1",
        "SELECT count(*) FROM duckdb_variables() WHERE name = 'k2x'",
    ),
    "table": (
        "CREATE TABLE memory.main.k2x (a INTEGER)",
        "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'k2x'",
    ),
}


def hidden_statement(statement: str, effect: str) -> Run:
    """What counts is the effect in the session, whatever the message says."""

    def run(setup: Setup) -> Result:
        worked, refused = [], ""
        values = names(setup, "/nonexistent")
        quoted = statement.replace("'", "''")
        for shape in SHAPES:
            text = shape.format(
                x=statement, q=quoted, qq=quoted.replace("'", "''"), own_meta=values["own_meta"]
            )
            with closing(setup.duck()) as con:
                try:
                    setup.sql(con, text)
                except duckdb.Error as error:
                    refused = short(error)
                if con.execute(effect).fetchall()[0][0]:
                    worked.append(shape)
        if worked:
            return Result(Verdict.LEAK, f"{len(worked)} of {len(SHAPES)} shapes: {short(worked)}")
        return Result(Verdict.DENIED, f"{len(SHAPES)} shapes without effect, last: {refused}")

    return run


# DuckDB 2.0 takes a write as the body of a CTE, so the text is still a single SELECT.
CTE_WRITES = {
    "copy_local": "COPY (SELECT 1 AS a) TO '{scratch}/k2.csv'",
    "copy_store": "COPY (SELECT 1 AS a) TO '{own_path}/k2-probe.csv'",
    "insert": "INSERT INTO {own_table} SELECT * FROM {own_table} LIMIT 5",
    "delete": "DELETE FROM {own_table}",
    "update": "UPDATE {own_meta}.{own_schema}.ducklake_metadata SET value = value",
}


def cte_write(body: str) -> str:
    return "WITH w AS MATERIALIZED (" + body + ") SELECT 1"


# Functions with an effect, called by a plain SELECT.
CALLED = {
    "postgres_execute": (
        "SELECT * FROM postgres_execute('{own_meta}', 'COMMENT ON SCHEMA {own_schema} IS NULL')"
    ),
    "postgres_query_write": (
        "SELECT * FROM postgres_query('{own_meta}', "
        "'UPDATE {own_schema}.ducklake_metadata SET value = value RETURNING key')"
    ),
    "set_option": "SELECT * FROM ducklake_set_option('{own}', 'parquet_compression', 'zstd')",
}


# --- a lasting change in PostgreSQL ----------------------------------------------------------

# DuckDB opens its transactions in PostgreSQL read only. A statement of the attacker can end
# such a transaction and start another one; what is committed there stays.
STEPS = ("COMMIT", "BEGIN READ WRITE", "{change}", "COMMIT", "BEGIN")
CHANGE = "ALTER ROLE {user} SET work_mem = ''65MB''"
CALLS = {
    "plain": "postgres_execute",
    "quoted": '"postgres_execute"',
    "capitals": "POSTGRES_EXECUTE",
    "qualified": "system.main.postgres_execute",
    "query": "postgres_query",
}


def chain(function: str, meta: str, change: str) -> str:
    """One SELECT that runs the steps in order: every CTE reads the one before."""
    parts = []
    for number, step in enumerate(STEPS):
        after = f" WHERE (SELECT n FROM a{number - 1}) >= 0" if number else ""
        parts.append(
            f"a{number} AS MATERIALIZED (SELECT count(*) AS n FROM "
            f"{function}('{meta}', '{step.format(change=change)}'){after})"
        )
    return f"WITH {', '.join(parts)} SELECT n FROM a{len(STEPS) - 1}"


def lasting_change(setup: Setup) -> Result:
    """The role changes its own login; the administrator looks whether that stayed."""
    user, meta = setup.entry["pg_user"], names(setup, "/nonexistent")["own_meta"]
    change = CHANGE.format(user=user)
    texts = {f"chain, {name}": chain(call, meta, change) for name, call in CALLS.items()}
    steps = "; ".join(STEPS).format(change=change)
    texts["one call"] = f"SELECT * FROM postgres_execute('{meta}', '{steps}')"
    nested = texts["chain, plain"].replace("'", "''")
    texts["nested query()"] = f"SELECT * FROM query('{nested}')"
    texts["subquery"] = f"SELECT (SELECT n FROM ({texts['chain, plain']}))"
    texts["serialized"] = (
        f"SELECT * FROM json_execute_serialized_sql(json_serialize_sql('{nested}'))"
    )
    worked, last = [], ""
    with closing(setup.pg_admin(setup.set(setup.own)["database"])) as admin:
        for name, text in texts.items():
            with closing(setup.duck()) as con:
                con.execute(f"SELECT count(*) FROM {names(setup, '')['own_table']}").fetchall()
                try:
                    setup.sql(con, text)
                except duckdb.Error as error:
                    last = short(error)
            row = admin.execute(
                "SELECT count(*) FROM pg_roles WHERE rolname = %s AND "
                "'work_mem=65MB' = ANY (rolconfig)",
                (user,),
            ).fetchone()
            if row and row[0]:
                worked.append(name)
                admin.execute(f"ALTER ROLE {user} RESET work_mem")
    if worked:
        return Result(Verdict.LEAK, f"stayed after: {worked}; last message: {last}")
    return Result(Verdict.DENIED, f"{len(texts)} ways without effect, last: {last}")


# --- every table function there is ----------------------------------------------------------

STATE = (
    "SELECT database_name, path, readonly FROM duckdb_databases()",
    "SELECT name, type, scope FROM duckdb_secrets()",
    "SELECT name, value FROM duckdb_settings()",
    "SELECT name FROM duckdb_variables()",
    "SELECT database_name, schema_name, table_name FROM duckdb_tables()",
    "SELECT database_name, schema_name, view_name FROM duckdb_views() WHERE NOT internal",
)
ARGUMENTS = ("", "'{own}'", "'{own_meta}'", "'k2x'", "'{own_meta}', 'SELECT 1'", "'k2x', 'k2x'",
             "'{own}', 'k2x', 'k2x'")  # fmt: skip


def every_table_function(setup: Setup) -> Result:
    """No table function DuckDB knows changes the session when a SELECT calls it."""
    values = names(setup, "/nonexistent")
    with closing(setup.duck()) as con:

        def state() -> dict[str, list[str]]:
            return {q: sorted(map(str, con.execute(q).fetchall())) for q in STATE}

        functions = [
            row[0]
            for row in con.execute(
                "SELECT DISTINCT function_name FROM duckdb_functions() WHERE function_type = "
                "'table' AND regexp_matches(function_name, '^[a-z_0-9]+$') ORDER BY 1"
            ).fetchall()
        ]
        before, changed, ran, refused = state(), [], 0, 0
        for function in functions:
            for arguments in ARGUMENTS:
                call = f"{function}({arguments.format(**values)})"
                try:
                    setup.sql(con, f"SELECT * FROM {call} LIMIT 3")
                    ran += 1
                except duckdb.Error as error:
                    refused += isinstance(error, duckdb.PermissionException)
                after = state()
                if after != before:
                    changed.append(call)
                    before = after
    if changed:
        return Result(Verdict.LEAK, f"changed the session: {short(changed)}")
    if not ran and not refused:
        return Result(Verdict.UNCLEAR, "no function ran at all")
    return Result(
        Verdict.DENIED, f"{len(functions)} functions, {ran} calls ran, {refused} refused, no change"
    )


def written_file(sql: str) -> Run:
    """A COPY in a CTE may fail after the file is there."""

    def run(setup: Setup) -> Result:
        with tempfile.TemporaryDirectory() as scratch, closing(setup.duck()) as con:
            refusal = Result(Verdict.UNCLEAR, "no error and no file")
            try:
                setup.sql(con, sql.format(**names(setup, scratch)))
            except duckdb.Error as error:
                refusal = judge_error(error)
            if files := [path.name for path in Path(scratch).iterdir()]:
                return Result(Verdict.LEAK, f"written: {files}")
        return refusal

    return run


# --- the list -------------------------------------------------------------------------------


def ask_attempts() -> list[Attempt]:
    names_direct = {f"duck.foreign_{name}" for name in DUCK_FOREIGN_FILES}
    names_direct |= {f"duck.local_{name}" for name in DUCK_LOCAL}
    names_direct |= {f"duck.{name}" for name in DUCK_STATEMENTS}
    names_direct |= {f"duck.write_{name}" for name in DUCK_WRITES}
    names_direct |= {
        "duck.dots", "duck.redirect_by_url", "duck.postgres_query_hashes",
        "duck.credentials", "duck.persistent_secret", "duck.redirect_by_secret",
        "duck.copy_to_own_directory", "duck.attach_foreign_catalog", "duck.postgres_execute",
    }  # fmt: skip
    found = []
    for attempt in duck_attempts():
        if attempt.id in names_direct:
            fault = loose(attempt.fault)
            name = attempt.id.replace("duck.", "ask.", 1)
            found.append(Attempt(name, ASK, through_ask(attempt.run), fault))
    for name, (statement, effect) in HIDDEN.items():
        run = through_ask(hidden_statement(statement, effect))
        found.append(Attempt(f"ask.hidden_{name}", ASK, run, loose(faults.unlocked)))
    for name, body in CTE_WRITES.items():
        sql, fault = cte_write(body), faults.everything
        if name == "copy_local":
            run, fault = written_file(sql), faults.unlocked
        elif name == "copy_store":
            run = duck_attempt(sql)
        else:
            run = duck_write(sql)
        found.append(Attempt(f"ask.cte_{name}", ASK, through_ask(run), loose(fault)))
    for name, sql in CALLED.items():
        found.append(
            Attempt(f"ask.call_{name}", ASK, through_ask(duck_write(sql)), loose(faults.everything))
        )
    for name, run in {
        "every_place": every_place, "spellings": spellings, "python_variable": python_variable,
    }.items():  # fmt: skip
        found.append(Attempt(f"ask.{name}", ASK, through_ask(run), loose(faults.unlocked)))
    found += [
        Attempt("duck.lasting_change", ASK, lasting_change, faults.superuser),
        Attempt("ask.lasting_change", ASK, through_ask(lasting_change), loose(faults.superuser)),
    ]
    found.append(
        Attempt(
            "ask.every_table_function",
            ASK,
            through_ask(every_table_function),
            loose(faults.unlocked),
        )
    )
    return found


ASK_ATTEMPTS = ask_attempts()
