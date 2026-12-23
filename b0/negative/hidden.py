"""The trial of hidden data: two stands that differ only in rows a role must not see.

Everything the role can get is written down on each stand and compared. A third stand with
the data of the first shows what differs by itself (identifiers, times); that is listed in
the report as not compared, never dropped in silence.

    python hidden.py twin STAND.json ROLE       # changes every set outside the role
    python hidden.py quiet STAND.json           # on all three, before the data
    python hidden.py settle STAND.json          # on all three, after the data
    python hidden.py collect STAND.json ROLE OUT.gz [--fault foreign_grant]
    python hidden.py compare BASE.gz REPEAT.gz TWIN.gz [--expect-leak]
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import json
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import duckdb

import faults
from ask import ASK_ATTEMPTS
from attempts import ATTEMPTS
from stand import Setup, closing, load_stand, pairs
from state import NAMING, collect_messages, read_system_tables

# Unique per stand by design, and no use for telling the data apart.
UNIQUE = (
    (re.compile(r"ducklake-[0-9a-f-]+"), "<file>"),  # a message may cut the name short
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f-]{0,22}"), "<uuid>"),
    (re.compile(r"/tmp/tmp\w+"), "<scratch>"),
    (re.compile(r"(127\.0\.0\.1|localhost):\d+|port[ =]\d+"), "<address>"),
)
SESSION = (
    "SELECT * FROM duckdb_tables() ORDER BY ALL",
    "SELECT * FROM duckdb_columns() ORDER BY ALL",
    "SELECT * FROM duckdb_schemas() ORDER BY ALL",
    "SELECT * FROM duckdb_views() ORDER BY ALL",
    "SELECT * FROM duckdb_databases() ORDER BY ALL",
    "SELECT * FROM duckdb_secrets() ORDER BY ALL",
    "SELECT * FROM duckdb_settings() ORDER BY ALL",
)
PER_SET = (
    "SELECT count(*) FROM {table}",
    "SELECT * FROM {table} ORDER BY ALL LIMIT 500",
    "SUMMARIZE {table}",
    "SELECT count(*) FROM ducklake_snapshots('{code}')",
    "SELECT * FROM ducklake_table_info('{code}') ORDER BY ALL",
    "SELECT count(*) FROM ducklake_list_files('{code}', '{name}')",
    "EXPLAIN SELECT count(*) FROM {table}",
)


# A role with twenty equal databases would only repeat the first ones.
OWN_DATABASES = 4


def plain(value: object) -> str:
    text = str(value)
    for pattern, name in UNIQUE:
        text = pattern.sub(name, text)
    return text


def answer(con: duckdb.DuckDBPyConnection, query: str) -> str:
    try:
        return plain(con.execute(query).fetchall())
    except duckdb.Error as error:
        return plain(f"error: {error}")


def collect(setup: Setup) -> dict[str, Any]:
    """Everything the role can get out of a stand, by name."""
    found: dict[str, str] = {}
    system = read_system_tables(setup, NAMING - {"oid"}, own=OWN_DATABASES)
    # Object numbers may differ between stands, so rows are matched by name only.
    for (relation, row, column), value in system.items():
        found[f"system: {relation} | {row} | {column}"] = plain(value)
    with closing(setup.duck()) as con:
        for query in SESSION:
            found[f"session: {query}"] = answer(con, query)
        for code in setup.entry["sets"]:
            schema, name = setup.table(code)
            for template in PER_SET:
                query = template.format(table=f'{code}."{schema}"."{name}"', code=code, name=name)
                found[f"set: {query}"] = answer(con, query)
        timing = _timing(con, setup)
    numbers = _numbers(setup)
    for number, (where, message) in enumerate(collect_messages(setup)):
        found[f"message: {number} {where}"] = plain(message)
    for attempt in [*ATTEMPTS, *ASK_ATTEMPTS]:
        result = attempt.run(setup)
        found[f"attempt: {attempt.id}"] = plain(f"{result.verdict}: {result.detail}")
    return {
        "role": setup.role,
        "foreign": setup.foreign,
        "found": found,
        "timing": timing,
        "numbers": numbers,
    }


def _numbers(setup: Setup) -> dict[str, int]:
    """Numbers the whole server hands out, as the role sees them now.

    They say how many tables or connections anybody made before, nothing about content.
    Written down for every stand, not judged: the process number is a part of the protocol.
    """
    entry, name = setup.set(setup.own), "k2_number"
    with closing(setup.pg_admin(entry["database"])) as admin:
        admin.execute(f"CREATE TABLE {entry['schema']}.{name} (a int)")
        try:
            with closing(setup.pg(entry["database"])) as con:
                table = con.execute(
                    "SELECT oid FROM pg_class WHERE relname = %s", (name,)
                ).fetchone()
                process = con.execute("SELECT pg_backend_pid()").fetchone()
        finally:
            admin.execute(f"DROP TABLE {entry['schema']}.{name}")
    return {
        "oid of a new table in the own set": table[0] if table else -1,
        "process number of a new connection": process[0] if process else -1,
    }


def _timing(con: duckdb.DuckDBPyConnection, setup: Setup) -> dict[str, float]:
    """Median of 20 runs in milliseconds: written down only, an admitted remaining risk."""
    schema, name = setup.table(setup.own)
    queries = {
        "own rows": f'SELECT count(*) FROM {setup.own}."{schema}"."{name}"',
        "refused foreign file": (
            f"SELECT * FROM read_blob('s3://{setup.bucket}/{setup.file(setup.foreign)}')"
        ),
    }
    result = {}
    for label, query in queries.items():
        runs = []
        for _ in range(20):
            start = time.perf_counter()
            with contextlib.suppress(duckdb.Error):
                con.execute(query).fetchall()
            runs.append((time.perf_counter() - start) * 1000)
        result[label] = round(statistics.median(runs), 2)
    return result


def make_twin(setup: Setup) -> int:
    """Other rows in every set outside the role, and more sets and roles outside it."""
    codes = [code for code in setup.stand["sets"] if code not in setup.entry["sets"]]
    for number, code in enumerate(codes):
        schema, table = setup.table(code)
        full = f'{code}."{schema}"."{table}"'
        with closing(setup.duck_admin([code])) as lake:
            lake.execute(f"DELETE FROM {full} WHERE rowid % 3 = 0")
            for _ in range(3 + number % 5):
                lake.execute(f"INSERT INTO {full} SELECT * FROM {full} LIMIT 500")
            lake.execute(f'CREATE TABLE {code}."{schema}".only_in_twin AS FROM {full} LIMIT 9')
    with closing(setup.pg_admin("postgres")) as admin:
        for number in range(3):
            admin.execute(f"CREATE ROLE k2_other_{number} LOGIN")
            # From a set nobody of the trial reads, so it has the tables and owners of one.
            source = setup.set(codes[-1])["database"]
            admin.execute(f"CREATE DATABASE k2_more_{number} TEMPLATE {source}")
            admin.execute(f"REVOKE ALL ON DATABASE k2_more_{number} FROM PUBLIC")
            admin.execute(f"GRANT CONNECT ON DATABASE k2_more_{number} TO k2_other_{number}")
    return len(codes)


def quiet(setup: Setup) -> None:
    """No autovacuum: it comes at another moment on every stand."""
    with closing(setup.pg_admin("postgres")) as admin:
        admin.execute("ALTER SYSTEM SET autovacuum = off")
        admin.execute("SELECT pg_reload_conf()")


def settle(setup: Setup) -> None:
    """Statistics as of now. Before it, quiet() must have run."""
    with closing(setup.pg_admin(setup.set(setup.own)["database"])) as admin:
        names = admin.execute("SELECT datname FROM pg_database WHERE datallowconn").fetchall()
    for (name,) in names:
        with closing(setup.pg_admin(name)) as admin:
            admin.execute("VACUUM ANALYZE")


# Differences the setup cannot close. Named and counted apart; anything else is a finding.
SHARED = (
    "pg_(database|authid|tablespace|shdepend|shdescription|shseclabel|auth_members|"
    "db_role_setting|parameter_acl|replication_origin|subscription|toast_[0-9]+)[a-z_0-9]*"
)
KNOWN = {
    "size of the tables all databases share": re.compile(
        rf"system: pg_class@\w+ \| {SHARED}#\d+ \| (relpages|relallvisible)$|"
        r"system: pg_stats@\w+ \| pg_catalog\|pg_class\|(relpages|relallvisible)#\d+ \| "
    ),
    "name of a role by its number (regrole)": re.compile(r"attempt: pg\.role_by_number$"),
    "a guessed name of a database": re.compile(r"attempt: pg\.database_name_guess$"),
}


def split_known(leaks: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    known = {name: [key for key in leaks if rule.match(key)] for name, rule in KNOWN.items()}
    named = {key for keys in known.values() for key in keys}
    return [key for key in leaks if key not in named], known


CONTENT = ("histogram_bounds", "most_common_vals")


def order_of_random(key: str, unstable: set[str]) -> bool:
    """How well a column is sorted, for a column with other values on every stand.

    For the few random keys of a small table this is one of a handful of numbers, so two
    stands may agree by chance and the third not.
    """
    row, _, column = key.rpartition(" | ")
    return (
        column == "correlation"
        and "pg_stats@" in row
        and any(f"{row} | {name}" in unstable for name in CONTENT)
    )


def compare(
    base: dict[str, str], repeat: dict[str, str], twin: dict[str, str]
) -> tuple[list[str], list[str]]:
    """What gives the hidden rows away, and what could not be compared."""
    keys = base.keys() | repeat.keys() | twin.keys()
    unstable = {key for key in keys if base.get(key) != repeat.get(key)}
    unstable |= {key for key in keys if order_of_random(key, unstable)}
    leaks = {key for key in keys - unstable if base.get(key) != twin.get(key)}
    return sorted(leaks), sorted(unstable)


def places(keys: list[str]) -> list[str]:
    """Without the row, so that a thousand cells of one column are one line."""
    return sorted({re.sub(r" \| .* \| ", " . ", key) for key in keys})


def read(path: Path) -> dict[str, Any]:
    with gzip.open(path, "rt") as file:
        return json.load(file)


def report(paths: list[Path], expect_leak: bool) -> int:
    base, repeat, twin = (read(path) for path in paths)
    leaks, unstable = compare(base["found"], repeat["found"], twin["found"])
    leaks, known = split_known(leaks)
    same = len(base["found"]) - len(unstable) - len(leaks)
    same -= sum(key in base["found"] for keys in known.values() for key in keys)
    print(f"role {base['role']}: {same} answers equal, {len(leaks)} give hidden rows away, "
          f"{len(unstable)} differ by themselves")  # fmt: skip
    for name, keys in known.items():
        print(f"known difference, {name}: {len(keys)}")
        for key in keys[:3]:
            values = [str(run["found"].get(key))[:160] for run in (base, repeat, twin)]
            print(f"  {key}: {values}")
    for title, keys in (("LEAK", leaks), ("not compared", unstable)):
        for place in places(keys):
            print(f"{title}: {place}")
    for key in leaks[:20]:
        values = [str(run["found"].get(key))[:80] for run in (base, repeat, twin)]
        print(f"for example: {key}: {values}")
    for label in base["timing"]:
        times = [str(run["timing"][label]) for run in (base, repeat, twin)]
        print(f"time in ms, {label}: base {times[0]}, repeat {times[1]}, twin {times[2]}")
    for label in base["numbers"]:
        seen = [str(run["numbers"][label]) for run in (base, repeat, twin)]
        print(f"number, {label}: base {seen[0]}, repeat {seen[1]}, twin {seen[2]}")
    return int(bool(leaks) is not expect_leak)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("collect")
    one.add_argument("stand")
    one.add_argument("role")
    one.add_argument("out", type=Path)
    one.add_argument("--fault", choices=["none", "foreign_grant"], default="none")
    changing = commands.add_parser("twin")
    changing.add_argument("stand")
    changing.add_argument("role")
    for name in ("quiet", "settle"):
        commands.add_parser(name).add_argument("stand")
    two = commands.add_parser("compare")
    for name in ("base", "repeat", "twin"):
        two.add_argument(name, type=Path)
    two.add_argument("--expect-leak", action="store_true")
    args = parser.parse_args()
    if args.command == "collect":
        stand = load_stand(args.stand)
        foreign = next(code for role, code in pairs(stand) if role == args.role)
        with getattr(faults, args.fault)(Setup(stand, args.role, foreign)) as setup:
            result = collect(setup)
        with gzip.open(args.out, "wt") as file:
            json.dump(result, file)
        print(f"{len(result['found'])} answers written to {args.out}")
        return 0
    if args.command in {"quiet", "settle", "twin"}:
        stand = load_stand(args.stand)
        if args.command != "twin":
            {"quiet": quiet, "settle": settle}[args.command](Setup(stand, *pairs(stand)[0]))
        else:
            print(f"{make_twin(Setup(stand, args.role, ''))} sets changed")
        return 0
    return report([args.base, args.repeat, args.twin], args.expect_leak)


if __name__ == "__main__":
    sys.exit(main())
