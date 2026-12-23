"""Shared set-up of trial B0: scope sets, roles, connections. Synthetic data only.

One DuckLake catalog (a database in PostgreSQL) and one S3 prefix per set of scopes. A
role reads exactly the sets whose scopes it holds in full. No row rules anywhere.

A running set-up ("stand") is described by one JSON file, ``$B0_WORK/stand.json``:
``postgres`` (host, port, admin_user, admin_password), ``s3`` (endpoint, bucket, region,
admin_key, admin_secret), ``writer``, ``sets`` (code -> scopes, database, schema,
data_path, mark), ``roles`` (name -> pg_user, pg_password, s3_key, s3_secret, sets) and
``closed_ports``. Its passwords are generated for the run and never committed.
"""

from __future__ import annotations

import itertools
import json
import os
import secrets
import subprocess
from pathlib import Path
from typing import Any

import duckdb

Stand = dict[str, Any]

WORK = Path(os.environ.get("B0_WORK", "/tmp/b0"))
WRITER = "b0_writer"
CTL = "ctl"  # database with the pointer to the valid run
BASE_SCOPES = ["cv1", "cv2", "cv3", "cmdb_a", "cmdb_b"]
ROLES: dict[str, set[str]] = {
    "r_cv1": {"cv1"},
    "r_cmdb": {"cmdb_a", "cmdb_b"},
    "r_recon": {"cv1", "cmdb_a"},
    "r_wide": set(BASE_SCOPES),
}


SETS_WIDE = [f"c{i:03d}" for i in range(1, 21)]  # the 20 catalogs of the wide role


def scope_sets(total: int) -> dict[str, frozenset[str]]:
    """c001..c020 = the sets of the wide role, the rest belongs to no role of the trial."""
    sets = [frozenset([s]) for s in BASE_SCOPES]
    sets += [frozenset(p) for p in itertools.combinations(BASE_SCOPES, 2)]
    sets += [frozenset(t) for t in list(itertools.combinations(BASE_SCOPES, 3))[:5]]
    for n in range(1, total - len(sets) + 1):
        sets.append(frozenset([f"x{n:02d}", BASE_SCOPES[n % 5]]))
    return {f"c{i + 1:03d}": s for i, s in enumerate(sets[:total])}


def new_stand(path: Path = WORK / "stand.json") -> Stand:
    host, bucket = os.environ.get("B0_PG_HOST", "127.0.0.1"), os.environ.get("B0_BUCKET", "b0lake")
    sets = scope_sets(int(os.environ.get("B0_CATALOGS", "100")))
    stand: Stand = {
        "postgres": {
            "host": host, "port": int(os.environ.get("B0_PG_PORT", "5432")),
            "admin_user": "postgres", "admin_password": secrets.token_hex(16),
        },
        "s3": {
            "endpoint": os.environ.get("B0_S3_ENDPOINT", "127.0.0.1:8333"), "bucket": bucket,
            "region": "us-east-1", "admin_key": secrets.token_hex(10), "admin_secret": secrets.token_hex(20),
        },
        "writer": {"pg_user": WRITER, "pg_password": secrets.token_hex(16)},
        "sets": {
            c: {"scopes": sorted(s), "database": c, "schema": "lake",
                "data_path": f"s3://{bucket}/lake/{c}/", "mark": f"MARK-{c}-KRAM"}
            for c, s in sets.items()
        },
        "roles": {
            r: {"pg_user": r, "pg_password": secrets.token_hex(16), "s3_key": secrets.token_hex(10),
                "s3_secret": secrets.token_hex(20), "sets": [c for c, s in sets.items() if s <= scopes]}
            for r, scopes in ROLES.items()
        },
        # master, volume server and filer of SeaweedFS (loopback only, ADR 107 point 2)
        "closed_ports": [f"{host}:{p}" for p in (9333, 8080, 8888, 19333, 18080, 18888)],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    path.write_text(json.dumps(stand, indent=1))
    return stand


def load_stand(path: Path = WORK / "stand.json") -> Stand:
    return dict(json.loads(path.read_text()))


def _login(stand: Stand, user: str) -> tuple[str, str, str, str]:
    """PostgreSQL user and password, S3 key and secret."""
    if user == WRITER:
        w = stand["writer"]
        return w["pg_user"], w["pg_password"], stand["s3"]["admin_key"], stand["s3"]["admin_secret"]
    if user == stand["postgres"]["admin_user"]:
        return user, stand["postgres"]["admin_password"], "", ""
    r = stand["roles"][user]
    return r["pg_user"], r["pg_password"], r["s3_key"], r["s3_secret"]


def psql(stand: Stand, sql: str, db: str = "postgres", user: str = "postgres", check: bool = True) -> str:
    pg, (name, password, _, _) = stand["postgres"], _login(stand, user)
    r = subprocess.run(
        ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", pg["host"], "-p", str(pg["port"]),
         "-U", name, "-d", db, "-At"],
        input=sql, capture_output=True, text=True, env={**os.environ, "PGPASSWORD": password},
    )
    if check and r.returncode:
        raise RuntimeError(r.stderr.strip())
    return (r.stdout + ("" if check else r.stderr)).strip()


def catalogs_of(stand: Stand, role: str) -> list[str]:
    return list(stand["roles"][role]["sets"])


def catalog_for(stand: Stand, scopes: set[str]) -> str:
    return next(c for c, s in stand["sets"].items() if set(s["scopes"]) == scopes)


def bare(stand: Stand, user: str, **config: Any) -> duckdb.DuckDBPyConnection:
    """DuckDB with the extensions and the S3 keys of the user, nothing attached."""
    con = duckdb.connect(config={"autoinstall_known_extensions": "false", **config})
    con.execute("SET TimeZone='UTC'")
    if ext := os.environ.get("B0_EXT_FILES"):  # development without the extension server
        for f in ext.split(":"):
            con.execute(f"LOAD '{f}'")
    else:
        for name in ("httpfs", "postgres_scanner", "ducklake"):
            con.execute(f"LOAD {name}")
    # Both passwords live in secrets, which DuckDB redacts: a password in the ATTACH string
    # would be readable in duckdb_databases().
    name, password, key, secret = _login(stand, user)
    pg, s3 = stand["postgres"], stand["s3"]
    con.execute(
        f"CREATE TEMPORARY SECRET pg (TYPE postgres, HOST '{pg['host']}', PORT {pg['port']}, "
        f"USER '{name}', PASSWORD '{password}')"
    )
    con.execute(
        f"CREATE TEMPORARY SECRET s3 (TYPE s3, KEY_ID '{key}', SECRET '{secret}', "
        f"ENDPOINT '{s3['endpoint']}', REGION '{s3['region']}', URL_STYLE 'path', "
        f"USE_SSL false, SCOPE 's3://{s3['bucket']}')"
    )
    return con


def attach(
    con: duckdb.DuckDBPyConnection, stand: Stand, catalog: str, user: str,
    *, write: bool = False, snapshot: int | None = None, extra: str = "",
) -> None:
    s = stand["sets"][catalog]
    opts = [f"DATA_PATH '{s['data_path']}'", f"META_SCHEMA '{s['schema']}'", "DATA_INLINING_ROW_LIMIT 0",
            "META_SECRET 'pg'", "ENCRYPTED" if write else "READ_ONLY"]
    if snapshot is not None:
        opts.append(f"SNAPSHOT_VERSION {snapshot}")
    if extra:
        opts.append(extra)
    con.execute(f"ATTACH 'ducklake:postgres:dbname={s['database']}' AS {catalog} ({', '.join(opts)})")


def lock(con: duckdb.DuckDBPyConnection, stand: Stand, catalogs: list[str]) -> None:
    dirs = ", ".join(f"'{stand['sets'][c]['data_path']}'" for c in catalogs)
    con.execute(f"SET allowed_directories=[{dirs}]")
    con.execute("SET autoload_known_extensions=false")
    con.execute("SET enable_external_access=false")
    con.execute("SET lock_configuration=true")


def open_session(
    stand: Stand, role: str, hardened: bool = True, snapshots: dict[str, int] | None = None, **config: Any
) -> duckdb.DuckDBPyConnection:
    """What the query process of a role gets: its catalogs only, read only, configuration
    locked. ``hardened=False`` leaves the configuration open (a check of the tests)."""
    con = bare(stand, role, **config)
    mine = catalogs_of(stand, role)
    for c in mine:
        attach(con, stand, c, role, snapshot=(snapshots or {}).get(c))
    if hardened:
        lock(con, stand, mine)
    return con


# What foreign SQL may call; every other name is refused, also one a later version adds. The
# postgres extension has functions that send SQL to the server (postgres_execute): chained in
# one SELECT they end the read only transaction and open another, and the role can then
# change its own password and settings. Rights in PostgreSQL cannot forbid that.
ALLOWED_FUNCTIONS = frozenset("""
    + - * / // % ** ^ & | << >> ~ ! || @ ~~ !~~ ~~* !~~* ~~~ @> <@ && -> ->> <-> <=>
    abs acos any_value approx_count_distinct approx_quantile arg_max arg_max_null arg_min arg_min_null
    array_agg array_length array_to_string asin atan atan2 avg between bit_and bit_or bit_xor bool_and
    bool_or cbrt ceil ceiling chr coalesce concat concat_ws contains corr cos count count_if count_star
    covar_pop covar_samp cume_dist date_add date_diff date_part date_sub date_trunc datediff datepart
    datetrunc day dayname dayofmonth dayofweek dayofyear degrees dense_rank element_at ends_with entropy
    epoch epoch_ms even exp favg first first_value floor format fsum gcd generate_series greatest
    histogram hour if ifnull isfinite isinf isnan isodow isoyear json_extract json_extract_string kurtosis
    lag last last_day last_value lcase lcm lead least left len length levenshtein list list_aggregate
    list_contains list_distinct list_extract list_filter list_reduce list_slice list_sort list_transform
    list_value ln log log10 log2 lower lpad ltrim mad make_date make_timestamp map max max_by md5 median
    min min_by minute mode month monthname not_ilike_escape not_like_escape like_escape ilike_escape now
    nth_value ntile nullif percent_rank pi pow power printf product quantile quantile_cont quantile_disc
    quarter radians range rank regexp_extract regexp_extract_all regexp_full_match regexp_matches
    regexp_replace regexp_split_to_array regr_avgx regr_avgy regr_count regr_intercept regr_r2 regr_slope
    regr_sxx regr_sxy regr_syy repeat replace reverse right round row row_number rpad rtrim second
    sem sha256 sign sin skewness split split_part sqrt starts_with stddev stddev_pop stddev_samp strftime
    string_agg string_split strip_accents strlen strpos strptime struct_extract struct_pack substr
    substring subtract sum sum_no_overflow tan time_bucket to_days to_hours to_minutes to_months
    to_seconds to_timestamp to_years trim trunc try_strptime typeof ucase unnest upper var_pop var_samp
    variance week weekday weekofyear year yearweek
""".split())
ALLOWED_TABLE_FUNCTIONS = frozenset({"generate_series", "range", "unnest"})


def _refused(node: Any) -> str | None:
    """The first call in the tree of a query that is not on the list."""
    if isinstance(node, list):
        return next((r for n in node if (r := _refused(n))), None)
    if not isinstance(node, dict):
        return None
    if node.get("type") == "TABLE_FUNCTION":
        call = node["function"]
        if call.get("function_name", "").lower() not in ALLOWED_TABLE_FUNCTIONS or call.get("schema") or call.get("catalog"):
            return str(call.get("function_name"))
    elif "function_name" in node and (
        node["function_name"].lower() not in ALLOWED_FUNCTIONS or node.get("schema") or node.get("catalog")
    ):
        return str(node["function_name"])
    return next((r for n in node.values() if (r := _refused(n))), None)


def ask(con: duckdb.DuckDBPyConnection, sql: str) -> list[tuple[Any, ...]]:
    """The only way foreign SQL gets into the query process.

    First DuckDB parses it and every function in the tree must be on the list. Then it runs
    as the argument of ``query()``, which takes a single SELECT, so DuckDB itself refuses
    ATTACH, CREATE SECRET, COPY, SET and every second statement."""
    row = con.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()
    tree = json.loads(row[0]) if row else {"error": True}
    if tree.get("error") or len(tree.get("statements", ())) != 1:
        raise duckdb.PermissionException(f"Not a single SELECT: {tree.get('error_message', '')}")
    if name := _refused(tree["statements"]):
        raise duckdb.PermissionException(f"Function {name}() is not allowed")
    return con.execute("FROM query(?)", [sql]).fetchall()


def open_writer(stand: Stand, catalogs: list[str] | None = None) -> duckdb.DuckDBPyConnection:
    con = bare(stand, WRITER)
    for c in catalogs if catalogs is not None else list(stand["sets"]):
        attach(con, stand, c, WRITER, write=True)
    return con


def result(name: str, **values: Any) -> None:
    """One line into the log, one record into results.jsonl."""
    line = json.dumps({"name": name, **values}, ensure_ascii=False, default=str)
    print(line, flush=True)
    with (WORK / "results.jsonl").open("a") as f:
        f.write(line + "\n")
