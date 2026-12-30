"""SQL guard for ``query_sql`` (ADR 039).

Accepts exactly one read-only query (SELECT, set operations, CTEs) that reads only the
data views the caller may use, and returns it re-rendered with a row limit. The guard
is the first of three layers; the query then runs on a DuckDB connection whose lake is
attached read-only, with external file access disabled and the configuration locked
(see ``xomtra_mcp.data``), and the views it can see are already filtered by policy.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from dataclasses import dataclass
from typing import Any

import duckdb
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
        return _validate(sql, allowed_views, max_rows=max_rows)
    except RecursionError as err:
        # A query DuckDB reads but whose tree is deeper than Python can walk (e.g. thousands
        # of tables in one FROM). Refuse it rather than let the error escape as a traceback.
        raise SQLRejected("The query is nested too deeply") from err


def _validate(sql: str, allowed_views: frozenset[str], *, max_rows: int) -> GuardedQuery:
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

    # Second layer (ADR 162): re-parse the query DuckDB will actually run (sqlglot has
    # re-rendered it into DuckDB's own spelling) on an empty connection, and require every
    # function, table and node to be on the allow-lists. The deny-list above and this
    # allow-list must both pass; they are disjoint by construction (tested).
    check_tree(root.sql(dialect="duckdb"), allowed_views)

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


# ---- the allow-list layer over DuckDB's own parse tree (ADR 162) ------------------------
#
# ``query_sql`` is the only boundary between roles for Home Assistant data, so a function
# the deny-list above forgot would cross it. This layer turns the question around: it parses
# the query again with ``json_serialize_sql`` on a separate, empty connection (no lake, so
# nothing to leak) and walks DuckDB's own tree, requiring every function, table and node to
# be one we listed. Anything unknown -- a function off the list, a qualified name, a node
# type a later DuckDB might add -- is refused (fail-closed). A macro is opened by the engine
# only after this check, so each allowed macro's body must call only allowed functions too,
# with one pinned exception: ``json_group_object`` calls ``error``, whose text is fixed and
# carries no data (test_an_allowed_macro_calls_only_allowed_functions pins the exact set).
# The list is pinned to this DuckDB version by a fingerprint of the signatures, so an upgrade
# that changes them trips CI (ADR 162, decision 5 of the ADR).

# Regenerating after a DuckDB upgrade: `test_the_lists_are_of_this_engine` fails because the
# version or a signature changed. To update, on the new DuckDB: (1) list the engine's
# functions, aggregates and node types (``SELECT ... FROM duckdb_functions()`` and
# ``json_serialize_sql`` of sample queries, as the lists below were built); (2) review every
# added or changed function for one that reads a file, the network, settings, the catalog or
# sequences and leave it off, keeping the allow-list and the deny-list disjoint; (3) set
# ``DUCKDB_VERSION``, the four lists and ``ALLOWED_FUNCTIONS_FINGERPRINT`` (the value printed
# by ``signature_fingerprint``); (4) re-run the differential test
# (``test_no_accepted_function_depends_on_what_is_hidden``) and the fingerprint test. The pin
# is deliberate: no DuckDB upgrade reaches query_sql without this review (ADR 162, decision 5).
DUCKDB_VERSION = "2.0.1"
ALLOWED_FUNCTIONS_FINGERPRINT = "18b60065abe236877a683a5d7a125ef70959e6ba85177366bbd83b337120bca4"

ALLOWED_FUNCTIONS: frozenset[str] = frozenset(
    {
        "!~~",
        "!~~*",
        "%",
        "&",
        "&&",
        "*",
        "**",
        "+",
        "-",
        "->>",
        "/",
        "//",
        "<->",
        "<<",
        "<=>",
        "<@",
        ">>",
        "@",
        "@>",
        "^",
        "^@",
        "abs",
        "acos",
        "acosh",
        "add",
        "age",
        "aggregate",
        "ago",
        "alias",
        "any_value",
        "apply",
        "approx_count_distinct",
        "approx_quantile",
        "approx_top_k",
        "arbitrary",
        "arg_max",
        "arg_max_null",
        "arg_max_nulls_last",
        "arg_min",
        "arg_min_null",
        "arg_min_nulls_last",
        "argmax",
        "argmin",
        "array_agg",
        "array_aggr",
        "array_aggregate",
        "array_append",
        "array_apply",
        "array_cat",
        "array_concat",
        "array_contains",
        "array_cosine_distance",
        "array_cosine_similarity",
        "array_cross_product",
        "array_distance",
        "array_distinct",
        "array_dot_product",
        "array_extract",
        "array_filter",
        "array_grade_up",
        "array_has",
        "array_has_all",
        "array_has_any",
        "array_indexof",
        "array_inner_product",
        "array_intersect",
        "array_length",
        "array_negative_dot_product",
        "array_negative_inner_product",
        "array_pop_back",
        "array_pop_front",
        "array_position",
        "array_prepend",
        "array_push_back",
        "array_push_front",
        "array_reduce",
        "array_resize",
        "array_reverse",
        "array_reverse_sort",
        "array_select",
        "array_slice",
        "array_sort",
        "array_to_json",
        "array_to_string",
        "array_to_string_comma_default",
        "array_transform",
        "array_unique",
        "array_value",
        "array_where",
        "array_zip",
        "ascii",
        "asin",
        "asinh",
        "atan",
        "atan2",
        "atanh",
        "avg",
        "bar",
        "base64",
        "bin",
        "binom",
        "bit_and",
        "bit_count",
        "bit_length",
        "bit_or",
        "bit_position",
        "bit_xor",
        "bitstring",
        "bool_and",
        "bool_or",
        "cardinality",
        "cbrt",
        "ceil",
        "ceiling",
        "century",
        "char_length",
        "character_length",
        "chr",
        "concat",
        "concat_ws",
        "contains",
        "corr",
        "cos",
        "cosh",
        "cot",
        "count",
        "count_if",
        "count_star",
        "countif",
        "covar_pop",
        "covar_samp",
        "cume_dist",
        "current_date",
        "current_localtime",
        "current_localtimestamp",
        "damerau_levenshtein",
        "date_add",
        "date_diff",
        "date_part",
        "date_sub",
        "date_trunc",
        "datediff",
        "datepart",
        "datesub",
        "datetrunc",
        "day",
        "dayname",
        "dayofmonth",
        "dayofweek",
        "dayofyear",
        "days_in_month",
        "decade",
        "decimal_average",
        "decimal_division",
        "decode",
        "degrees",
        "dense_rank",
        "divide",
        "editdist3",
        "element_at",
        "encode",
        "ends_with",
        "entropy",
        "epoch",
        "epoch_ms",
        "epoch_ns",
        "epoch_us",
        "equi_width_bins",
        "era",
        "even",
        "exp",
        "factorial",
        "favg",
        "fdiv",
        "fill",
        "filter",
        "first",
        "first_value",
        "flatten",
        "floor",
        "fmod",
        "format",
        "format_bytes",
        "formatreadabledecimalsize",
        "formatreadablesize",
        "from_base64",
        "from_binary",
        "from_hex",
        "from_json",
        "from_json_strict",
        "fsum",
        "gamma",
        "gcd",
        "generate_series",
        "generate_subscripts",
        "geomean",
        "geometric_mean",
        "get_bit",
        "get_current_time",
        "get_current_timestamp",
        "grade_up",
        "greatest",
        "greatest_common_divisor",
        "group_concat",
        "hamming",
        "hash",
        "hex",
        "histogram",
        "histogram_exact",
        "hour",
        "if",
        "ilike_escape",
        "instr",
        "isfinite",
        "isinf",
        "isnan",
        "isodow",
        "isoyear",
        "jaccard",
        "jaro_similarity",
        "jaro_winkler_similarity",
        "json",
        "json_array",
        "json_array_length",
        "json_contains",
        "json_deep_merge",
        "json_exists",
        "json_extract",
        "json_extract_path",
        "json_extract_path_text",
        "json_extract_string",
        "json_group_array",
        "json_group_object",
        "json_group_structure",
        "json_insert",
        "json_keys",
        "json_merge_patch",
        "json_merge_patch_diff",
        "json_normalize",
        "json_object",
        "json_pretty",
        "json_quote",
        "json_remove",
        "json_replace",
        "json_set",
        "json_strip_nulls",
        "json_structure",
        "json_transform",
        "json_transform_strict",
        "json_type",
        "json_valid",
        "json_value",
        "julian",
        "kahan_sum",
        "kurtosis",
        "kurtosis_pop",
        "lag",
        "last",
        "last_day",
        "last_value",
        "lcase",
        "lcm",
        "lead",
        "least",
        "least_common_multiple",
        "left",
        "left_grapheme",
        "len",
        "length",
        "length_grapheme",
        "levenshtein",
        "lgamma",
        "like_escape",
        "list",
        "list_aggr",
        "list_aggregate",
        "list_any_value",
        "list_append",
        "list_apply",
        "list_approx_count_distinct",
        "list_avg",
        "list_bit_and",
        "list_bit_or",
        "list_bit_xor",
        "list_bool_and",
        "list_bool_or",
        "list_cat",
        "list_concat",
        "list_contains",
        "list_cosine_distance",
        "list_cosine_similarity",
        "list_count",
        "list_distance",
        "list_distinct",
        "list_dot_product",
        "list_element",
        "list_entropy",
        "list_extract",
        "list_filter",
        "list_first",
        "list_grade_up",
        "list_has",
        "list_has_all",
        "list_has_any",
        "list_histogram",
        "list_indexof",
        "list_inner_product",
        "list_intersect",
        "list_kurtosis",
        "list_kurtosis_pop",
        "list_last",
        "list_mad",
        "list_max",
        "list_median",
        "list_min",
        "list_mode",
        "list_negative_dot_product",
        "list_negative_inner_product",
        "list_pack",
        "list_position",
        "list_prepend",
        "list_product",
        "list_reduce",
        "list_resize",
        "list_reverse",
        "list_reverse_sort",
        "list_select",
        "list_sem",
        "list_skewness",
        "list_slice",
        "list_sort",
        "list_stddev_pop",
        "list_stddev_samp",
        "list_string_agg",
        "list_sum",
        "list_transform",
        "list_unique",
        "list_value",
        "list_var_pop",
        "list_var_samp",
        "list_where",
        "list_zip",
        "listagg",
        "ln",
        "log",
        "log10",
        "log2",
        "lower",
        "lpad",
        "ltrim",
        "lttb",
        "mad",
        "make_date",
        "make_time",
        "make_timestamp",
        "make_timestamp_ms",
        "make_timestamp_ns",
        "make_timestamptz",
        "map",
        "map_concat",
        "map_contains",
        "map_contains_entry",
        "map_contains_value",
        "map_entries",
        "map_extract",
        "map_extract_value",
        "map_from_entries",
        "map_keys",
        "map_values",
        "max",
        "max_by",
        "md5",
        "md5_number",
        "md5_number_lower",
        "md5_number_upper",
        "mean",
        "median",
        "microsecond",
        "millennium",
        "millisecond",
        "min",
        "min_by",
        "minute",
        "mismatches",
        "mod",
        "mode",
        "month",
        "monthname",
        "multiply",
        "nanosecond",
        "nextafter",
        "nfc_normalize",
        "normalized_interval",
        "now",
        "nth_value",
        "ntile",
        "nullif",
        "octet_length",
        "ord",
        "overlay",
        "parse_formatted_bytes",
        "percent_rank",
        "pi",
        "position",
        "pow",
        "power",
        "prefix",
        "printf",
        "product",
        "quantile",
        "quantile_cont",
        "quantile_disc",
        "quarter",
        "radians",
        "random",
        "range",
        "rank",
        "rank_dense",
        "reduce",
        "regexp_escape",
        "regexp_extract",
        "regexp_extract_all",
        "regexp_full_match",
        "regexp_matches",
        "regexp_replace",
        "regexp_split_to_array",
        "regexp_split_to_table",
        "regr_avgx",
        "regr_avgy",
        "regr_count",
        "regr_intercept",
        "regr_r2",
        "regr_slope",
        "regr_sxx",
        "regr_sxy",
        "regr_syy",
        "repeat",
        "replace",
        "reservoir_quantile",
        "reverse",
        "right",
        "right_grapheme",
        "round",
        "round_even",
        "roundbankers",
        "row",
        "row_number",
        "row_to_json",
        "rpad",
        "rtrim",
        "second",
        "sem",
        "set_bit",
        "sha1",
        "sha256",
        "sign",
        "signbit",
        "sin",
        "sinh",
        "skewness",
        "split",
        "split_part",
        "sqrt",
        "starts_with",
        "stddev",
        "stddev_pop",
        "stddev_samp",
        "str_split",
        "str_split_regex",
        "strftime",
        "string_agg",
        "string_split",
        "string_split_regex",
        "string_to_array",
        "strip_accents",
        "strlen",
        "strpos",
        "strptime",
        "struct_concat",
        "struct_contains",
        "struct_extract",
        "struct_extract_at",
        "struct_has",
        "struct_indexof",
        "struct_insert",
        "struct_keys",
        "struct_pack",
        "struct_position",
        "struct_update",
        "struct_values",
        "substr",
        "substring",
        "substring_grapheme",
        "subtract",
        "suffix",
        "sum",
        "sumkahan",
        "tan",
        "tanh",
        "time_bucket",
        "timezone",
        "timezone_hour",
        "timezone_minute",
        "to_base",
        "to_base64",
        "to_binary",
        "to_centuries",
        "to_days",
        "to_decades",
        "to_hex",
        "to_hours",
        "to_json",
        "to_microseconds",
        "to_millennia",
        "to_milliseconds",
        "to_minutes",
        "to_months",
        "to_quarters",
        "to_seconds",
        "to_timestamp",
        "to_weeks",
        "to_years",
        "today",
        "transaction_timestamp",
        "translate",
        "trim",
        "trunc",
        "try_strptime",
        "typeof",
        "ucase",
        "unbin",
        "unhex",
        "unicode",
        "union_extract",
        "union_tag",
        "union_value",
        "unnest",
        "upper",
        "uuid_extract_timestamp",
        "uuid_extract_version",
        "var_pop",
        "var_samp",
        "variance",
        "variant_array_length",
        "variant_contains",
        "variant_exists",
        "variant_extract",
        "variant_extract_string",
        "variant_group_array",
        "variant_group_object",
        "variant_keys",
        "variant_type",
        "variant_typeof",
        "wavg",
        "week",
        "weekday",
        "weekofyear",
        "weighted_avg",
        "xor",
        "year",
        "yearweek",
        "|",
        "||",
        "~",
        "~~",
        "~~*",
        "~~~",
    }
)

ALLOWED_AGGREGATES: frozenset[str] = frozenset(
    {
        "any_value",
        "approx_count_distinct",
        "approx_quantile",
        "approx_top_k",
        "arbitrary",
        "arg_max",
        "arg_max_null",
        "arg_max_nulls_last",
        "arg_min",
        "arg_min_null",
        "arg_min_nulls_last",
        "argmax",
        "argmin",
        "array_agg",
        "avg",
        "bit_and",
        "bit_or",
        "bit_xor",
        "bool_and",
        "bool_or",
        "corr",
        "count",
        "count_if",
        "count_star",
        "countif",
        "covar_pop",
        "covar_samp",
        "decimal_average",
        "entropy",
        "favg",
        "first",
        "fsum",
        "group_concat",
        "histogram",
        "histogram_exact",
        "kahan_sum",
        "kurtosis",
        "kurtosis_pop",
        "last",
        "list",
        "listagg",
        "lttb",
        "mad",
        "max",
        "max_by",
        "mean",
        "median",
        "min",
        "min_by",
        "mode",
        "product",
        "quantile",
        "quantile_cont",
        "quantile_disc",
        "regr_avgx",
        "regr_avgy",
        "regr_count",
        "regr_intercept",
        "regr_r2",
        "regr_slope",
        "regr_sxx",
        "regr_sxy",
        "regr_syy",
        "reservoir_quantile",
        "sem",
        "skewness",
        "stddev",
        "stddev_pop",
        "stddev_samp",
        "string_agg",
        "sum",
        "sumkahan",
        "var_pop",
        "var_samp",
        "variance",
        "variant_group_object",
    }
)

_EXPRESSION_CLASSES = frozenset(
    {
        "BETWEEN",
        "CASE",
        "CAST",
        "COLLATE",
        "COLUMN_REF",
        "COMPARISON",
        "CONJUNCTION",
        "CONSTANT",
        "FUNCTION",
        "LAMBDA",
        "OPERATOR",
        "POSITIONAL_REFERENCE",
        "STAR",
        "SUBQUERY",
        "TYPE",
        "WINDOW",
    }
)

_EXPRESSION_TYPES = frozenset(
    {
        "ARRAY_CONSTRUCTOR",
        "ARRAY_EXTRACT",
        "ARRAY_SLICE",
        "CASE_EXPR",
        "COLLATE",
        "COLUMN_REF",
        "COMPARE_BETWEEN",
        "COMPARE_DISTINCT_FROM",
        "COMPARE_EQUAL",
        "COMPARE_GREATERTHAN",
        "COMPARE_GREATERTHANOREQUALTO",
        "COMPARE_IN",
        "COMPARE_LESSTHAN",
        "COMPARE_LESSTHANOREQUALTO",
        "COMPARE_NOTEQUAL",
        "COMPARE_NOT_DISTINCT_FROM",
        "CONJUNCTION_AND",
        "CONJUNCTION_OR",
        "FUNCTION",
        "GROUPING_FUNCTION",
        "LAMBDA",
        "OPERATOR_CAST",
        "OPERATOR_COALESCE",
        "OPERATOR_IS_NOT_NULL",
        "OPERATOR_IS_NULL",
        "OPERATOR_NOT",
        "OPERATOR_TRY",
        "OPERATOR_UNPACK",
        "POSITIONAL_REFERENCE",
        "STAR",
        "STRUCT_EXTRACT",
        "SUBQUERY",
        "TYPE",
        "VALUE_CONSTANT",
        "WINDOW_AGGREGATE",
        "WINDOW_CUME_DIST",
        "WINDOW_FILL",
        "WINDOW_FIRST_VALUE",
        "WINDOW_LAG",
        "WINDOW_LAST_VALUE",
        "WINDOW_LEAD",
        "WINDOW_NTH_VALUE",
        "WINDOW_NTILE",
        "WINDOW_PERCENT_RANK",
        "WINDOW_RANK",
        "WINDOW_RANK_DENSE",
        "WINDOW_ROW_NUMBER",
    }
)

_STATEMENT_TYPES = frozenset(
    {
        "ASCENDING",
        "BASE_TABLE",
        "CTE_NODE",
        "DESCENDING",
        "DISTINCT_MODIFIER",
        "EMPTY",
        "EXPRESSION_LIST",
        "JOIN",
        "LIMIT_MODIFIER",
        "LIMIT_PERCENT_MODIFIER",
        "ORDER_DEFAULT",
        "ORDER_MODIFIER",
        "PIVOT",
        "RECURSIVE_CTE_NODE",
        "SELECT_NODE",
        "SET_OPERATION_NODE",
        "SHOW_REF",
        "SUBQUERY",
        "TABLE_FUNCTION",
    }
)

_WRAPPER_SHAPES = frozenset(
    {
        ("alias", "star_expr", "values"),
        ("aliases", "key_targets", "materialized", "payload_aggregates", "query_node"),
        ("catalog", "column", "schema", "table"),
        ("entries", "pivot_enum", "pivot_expressions", "unpivot_names"),
        ("expression", "name"),
        ("id", "type_info"),
        # The shape of a sample (TABLESAMPLE / USING SAMPLE) is deliberately NOT listed: a
        # sample is refused outright in _check_node (N162-3), so its node is never reached.
        ("key", "value"),
        ("kind", "text"),
        ("map",),
        ("named_param_map", "node"),
        ("path",),
        ("then_expr", "when_expr"),
    }
)

# Functions that take the name of an aggregate as a text argument and apply it; the named
# aggregate has to be on the allow-list too, given as a plain text constant (ADR 162).
_AGGREGATE_BY_TEXT = frozenset(
    {"list_aggregate", "list_aggr", "array_aggregate", "array_aggr", "aggregate"}
)

_SYSTEM_SCHEMAS = frozenset({"", "main", "pg_catalog"})
_SYSTEM_CATALOGS = frozenset({"", "system"})

# The query is only re-parsed here (``json_serialize_sql`` serialises the parse tree), never
# run, and the connection has no lake attached, so this layer reads no file, no network and
# no data -- there is no execution path to reach any.
_SERIALIZER = duckdb.connect()
_SERIALIZER_LOCK = threading.Lock()


def signature_fingerprint(con: duckdb.DuckDBPyConnection) -> str:
    """A hash of the signatures (and macro bodies) of the allowed functions, so a DuckDB
    version that changes them no longer matches the pinned value and CI fails."""
    rows = con.execute(
        "SELECT function_name, function_type, parameters::VARCHAR, parameter_types::VARCHAR, "
        "return_type, coalesce(macro_definition, '') FROM duckdb_functions() ORDER BY ALL"
    ).fetchall()
    kept = [r for r in rows if str(r[0]).lower() in ALLOWED_FUNCTIONS]
    blob = "\n".join("\x1f".join(str(cell) for cell in row) for row in kept)
    return hashlib.sha256(blob.encode()).hexdigest()


def check_tree(sql: str, allowed_views: frozenset[str]) -> None:
    """Validate ``sql`` against the allow-list using DuckDB's own parse tree (ADR 162).

    Raises :class:`SQLRejected` if the query uses anything not on the lists, or a tree the
    guard does not recognise. Reads nothing: the query is only re-parsed, never run.
    """
    try:
        with _SERIALIZER_LOCK:
            row = _SERIALIZER.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()
    except duckdb.Error as err:
        raise SQLRejected("The query cannot be read") from err
    try:
        tree = json.loads(row[0]) if row and row[0] is not None else None
    except (TypeError, ValueError) as err:
        raise SQLRejected("The query cannot be read") from err
    _check_tree(tree, allowed_views)


def _check_tree(tree: Any, allowed_views: frozenset[str]) -> None:
    try:
        if not isinstance(tree, dict) or tree.get("error") or len(tree["statements"]) != 1:
            raise SQLRejected("The query cannot be read")
        _walk(tree["statements"][0], frozenset(), allowed_views)
    except RecursionError as err:
        # A tree deeper than Python can walk (N162-2): refuse, do not let it escape.
        raise SQLRejected("The query is nested too deeply") from err
    except (KeyError, TypeError, AttributeError, IndexError) as err:
        raise SQLRejected("The query has a shape the guard does not know") from err


def _walk(node: Any, scope: frozenset[str], views: frozenset[str]) -> None:
    """Walk DuckDB's tree, refusing any node, function or table not on the lists."""
    if isinstance(node, list):
        for item in node:
            _walk(item, scope, views)
        return
    if not isinstance(node, dict):
        return
    node_type = _check_node(node, scope, views)

    # Recurse, tracking the names a WITH brings into scope exactly where DuckDB sees them:
    # a CTE's body is checked before its own name is in scope, and the scope of a WITH does
    # not leak to an enclosing query. A reserved or hidden table is thus refused wherever it
    # is read, even behind a WITH that shadows it (ADR 162, appendix A-4 on CTE scope).
    if node_type == "RECURSIVE_CTE_NODE":
        _walk(node.get("cte_map"), scope, views)
        _walk(node["left"], scope, views)
        scope = scope | {_ascii_lower(node["cte_name"])}
        for key, value in node.items():
            if key not in ("left", "cte_map"):
                _walk(value, scope, views)
        return
    cte_map = node.get("cte_map")
    entries = cte_map.get("map") if isinstance(cte_map, dict) else None
    if entries:
        for entry in entries:
            _walk(entry["value"], scope, views)
            scope = scope | {_ascii_lower(entry["key"])}
    for key, value in node.items():
        if key != "cte_map":
            _walk(value, scope, views)


def _check_node(node: dict[str, Any], scope: frozenset[str], views: frozenset[str]) -> Any:
    """Validate one node against the allow-lists and return its ``type``."""
    # A sample (TABLESAMPLE or USING SAMPLE) draws rows by their place among ALL rows, the
    # hidden ones included, so it can tell how many hidden rows lie between the visible ones
    # (N162-3). It is refused wherever it hangs (a table or a SELECT node carries it).
    if node.get("sample") is not None:
        raise SQLRejected("Sampling (TABLESAMPLE or USING SAMPLE) is not allowed")
    node_class = node.get("class")
    node_type = node.get("type")
    if node_class is None and not isinstance(node_type, str):
        # A part with neither a class nor a type (an argument, a key/value, ...): only the
        # shapes we have enumerated are known; a new one is refused.
        if tuple(sorted(node)) not in _WRAPPER_SHAPES:
            raise SQLRejected("The query has a part the guard does not know")
        return node_type
    if node_class is not None:
        # An expression node carries both a class and a type.
        if not isinstance(node_type, str):
            raise SQLRejected("A node has no type")
        if node_type not in _EXPRESSION_TYPES:
            raise SQLRejected(f"Unknown expression {node_type}")
        if node_class not in _EXPRESSION_CLASSES:
            raise SQLRejected(f"Unknown node {node_class}")
        if node_class in ("FUNCTION", "WINDOW"):
            _check_function(node)
        return node_type
    # A statement, table or modifier node carries only a type.
    if node_type not in _STATEMENT_TYPES:
        raise SQLRejected(f"Unknown node {node_type}")
    if node_type == "BASE_TABLE":
        _check_base_table(node, scope, views)
    elif node_type == "TABLE_FUNCTION" and (
        _ascii_lower(node["function"]["function_name"]) != "unnest"
    ):
        raise SQLRejected("Table functions are not allowed")
    elif node_type == "SHOW_REF" and (
        not node.get("query") or node.get("show_type") not in ("DESCRIBE", "SUMMARY")
    ):
        raise SQLRejected("SHOW is not allowed")
    return node_type


def _check_function(node: dict[str, Any]) -> None:
    raw = node.get("function_name")
    if not isinstance(raw, str):
        raise SQLRejected("A function has no name")
    name = _ascii_lower(raw)
    if (node.get("schema") or "") not in _SYSTEM_SCHEMAS or (
        node.get("catalog") or ""
    ) not in _SYSTEM_CATALOGS:
        raise SQLRejected(f"Function {name}() is qualified")
    if name not in ALLOWED_FUNCTIONS:
        raise SQLRejected(f"Function {name}() is not allowed")
    if name in _AGGREGATE_BY_TEXT:
        _check_aggregate_by_text(node)


def _check_aggregate_by_text(node: dict[str, Any]) -> None:
    """``list_aggregate([x], 'max')`` runs the aggregate named in the text, so that name has
    to be a plain text constant on the allow-list of aggregates (ADR 162)."""
    arguments = node["arguments"]
    second = arguments[1]["expression"] if len(arguments) > 1 else {}
    literal = second.get("literal") if second.get("class") == "CONSTANT" else None
    if (
        not isinstance(literal, dict)
        or literal.get("kind") != "STRING"
        or _ascii_lower(literal["text"]) not in ALLOWED_AGGREGATES
    ):
        raise SQLRejected("The aggregate named in the text is not allowed")


def _check_base_table(node: dict[str, Any], scope: frozenset[str], views: frozenset[str]) -> None:
    if node.get("schema_name") or node.get("catalog_name") or node.get("at_clause"):
        raise SQLRejected(f"Use the view names without a schema ({node['table_name']!r})")
    name = _ascii_lower(node["table_name"])
    if name not in scope and name not in views:
        raise SQLRejected(f"Unknown or not permitted view {node['table_name']!r}")
