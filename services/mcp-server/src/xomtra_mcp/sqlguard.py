"""SQL guard for ``query_sql`` (ADR 039).

Accepts exactly one read-only query (SELECT, set operations, CTEs) that reads only the
data views the caller may use, and returns it re-rendered with a row limit. The guard
is the first of three layers; the query then runs on a DuckDB connection whose lake is
attached read-only, with external file access disabled and the configuration locked
(see ``xomtra_mcp.data``), and the views it can see are already filtered by policy.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

MAX_SQL_LENGTH = 20_000

# Functions that read files or the network, run or plan SQL from a string, or expose the
# engine's configuration, secrets, catalog (pg_get_*, format_type and get_block_size are
# macros over duckdb_*() and pragma_*()) or the statistics of a whole table. The last are
# kept from a caller only by this list: `stats` returns them directly, and `bitstring_agg`
# without an explicit min and max sizes its result from the column's min/max statistics,
# so the length of the result tells the range of the rows a policy view leaves out.
# External access is also disabled in the engine.
_DENIED_FUNCTION = re.compile(
    r"^(read_\w*|\w*_scan|glob|query|query_table|sniff_csv|parquet_\w*|iceberg_\w*|"
    r"delta_\w*|ducklake_\w*|duckdb_\w*|pragma_\w*|postgres_\w*|sqlite_\w*|mysql_\w*|"
    r"getenv|current_setting|which_secret|json_execute_\w*|json_serialize_\w*|"
    r"json_deserialize_\w*|pg_get_\w*|format_type|get_block_size|stats|bitstring_agg|"
    r"from_substrait\w*|get_substrait\w*|"
    r"load_aws_credentials|checkpoint|force_checkpoint|enable_\w*|disable_\w*|"
    r"sql_auto_complete|test_\w*|http_\w*|\w*_secret\w*)$"
)
# Names of DuckDB's catalog views; a CTE may not take them (defense in depth).
_RESERVED_NAME = re.compile(r"^(duckdb_|sqlite_|pg_|information_schema$)")
_ALLOWED_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except)


class SQLRejected(ValueError):  # noqa: N818 - message is shown to the caller
    """The query is not allowed."""


@dataclass(frozen=True, slots=True)
class GuardedQuery:
    sql: str
    views: frozenset[str]


def _ascii_lower(value: str) -> str:
    """Lower-case ASCII ``A`` to ``Z`` only. DuckDB folds only ASCII when it resolves a name,
    so a letter outside ASCII (e.g. U+212A KELVIN SIGN, which Python would fold to ``k``)
    must stay distinct here, or the guard would treat a name as one DuckDB reads otherwise."""
    return value.translate(_ASCII_LOWER)


_ASCII_LOWER = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return _ascii_lower(str(node.name))
    return _ascii_lower(node.sql_name())


def check(sql: str, allowed_views: frozenset[str], *, max_rows: int) -> GuardedQuery:
    """Validate ``sql`` and return it with ``LIMIT max_rows + 1`` (to detect truncation)."""
    if len(sql) > MAX_SQL_LENGTH:
        raise SQLRejected(f"Query is longer than {MAX_SQL_LENGTH} characters")
    try:
        statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except ParseError as err:
        raise SQLRejected(f"Cannot parse the query: {err.errors[0]['description']}") from err
    if len(statements) != 1:
        raise SQLRejected("Exactly one statement is allowed")
    root = statements[0]
    if not isinstance(root, _ALLOWED_ROOTS):
        raise SQLRejected("Only SELECT queries are allowed")

    for node in root.walk():
        if isinstance(node, (exp.DML, exp.DDL, exp.Command, exp.Pragma, exp.Set)):
            raise SQLRejected(f"{node.key.upper()} is not allowed")

    used = _check_tables(root, allowed_views)

    for func in root.find_all(exp.Func):
        name = _function_name(func)
        if _DENIED_FUNCTION.match(name):
            raise SQLRejected(f"Function {name}() is not allowed")

    limit = root.args.get("limit")
    current = _literal_limit(limit)
    if current is None or current > max_rows + 1:
        root = root.limit(max_rows + 1, copy=False)
    return GuardedQuery(sql=root.sql(dialect="duckdb"), views=frozenset(used))


def _check_tables(root: exp.Expression, allowed_views: frozenset[str]) -> set[str]:
    """Every table must be a permitted view (or a CTE in scope); returns the views."""
    for cte in root.find_all(exp.CTE):
        if _RESERVED_NAME.match(_name(cte.alias_or_name)):
            raise SQLRejected(f"The name {cte.alias_or_name!r} is reserved")
    used: set[str] = set()
    for table in root.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise SQLRejected("Table functions and file paths are not allowed")
        if table.args.get("db") or table.args.get("catalog"):
            raise SQLRejected(
                f"Use the view names without a schema ({table.sql(dialect='duckdb')})"
            )
        name = _name(table.name)
        if _refers_to_cte(table, name):
            continue
        if name not in allowed_views:
            available = ", ".join(sorted(allowed_views)) or "none"
            raise SQLRejected(f"Unknown or not permitted view {name!r} (available: {available})")
        used.add(name)
    return used


def _name(value: str) -> str:
    return _ascii_lower(str(value))


def _refers_to_cte(table: exp.Table, name: str) -> bool:
    """Whether DuckDB resolves ``table`` to a CTE, not to a catalog object of that name.

    A CTE is visible in the body of its own query and in the CTEs after it in the same
    ``WITH``. A CTE sees itself only in the recursive part (the right side of the
    UNION) of a ``WITH RECURSIVE``; elsewhere its own name means what it means outside
    that ``WITH`` (a CTE of an enclosing query, or the catalog object). When unsure,
    answer False: the name must then be a permitted view.
    """
    child: exp.Expr = table
    parent = table.parent
    while parent is not None:
        if isinstance(parent, exp.With) and isinstance(child, exp.CTE):
            ctes = parent.expressions
            index = next(i for i, cte in enumerate(ctes) if cte is child)
            if name in {_name(c.alias_or_name) for c in ctes[:index]}:
                return True
            body = child.this
            if (
                _name(child.alias_or_name) == name
                and parent.args.get("recursive")
                and isinstance(body, exp.Union)
                and _is_within(table, body.expression)
            ):
                return True
            # Not visible here: look in the WITH of enclosing queries, but the query
            # that owns this WITH does not count as the CTE's scope.
            child, parent = parent, parent.parent
            if parent is not None:
                child, parent = parent, parent.parent
            continue
        with_ = parent.args.get("with_")
        if (
            isinstance(with_, exp.With)
            and child is not with_
            and name in {_name(c.alias_or_name) for c in with_.expressions}
        ):
            return True
        child, parent = parent, parent.parent
    return False


def _is_within(node: exp.Expr, ancestor: exp.Expr) -> bool:
    current: exp.Expr | None = node
    while current is not None:
        if current is ancestor:
            return True
        current = current.parent
    return False


def _literal_limit(limit: exp.Expression | None) -> int | None:
    if limit is None:
        return None
    value = limit.args.get("expression")
    if isinstance(value, exp.Literal) and value.is_int:
        return int(value.this)
    return None
