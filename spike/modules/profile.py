"""M01 and M03: what the columns of a source look like and how its tables hang together.

For a source without a description. Both only propose, a person confirms (ADR 137). A
profile holds no text of the source: the smallest and largest value only of numbers and
times, of a text only its length.
"""

from collections.abc import Iterable
from dataclasses import dataclass

import duckdb

from spike.modules.episodes import Row, rows

COLUMNS = """
SELECT table_name, column_name, data_type FROM information_schema.columns
WHERE table_name IN (SELECT unnest($tables)) ORDER BY table_name, ordinal_position
"""

PROFILE = """
SELECT count(*) AS rows, count(*) - count({column}) AS missing,
    count(DISTINCT {column}) AS different, {low} AS low, {high} AS high,
    {shortest} AS shortest, {longest} AS longest
FROM {table}
"""

# Without a named part (WITH): a table of the source could have the same name.
INCLUDED = """
SELECT count(p.v) / nullif(count(c.v), 0) AS found,
    count(p.v) / (SELECT count(DISTINCT {parent_column}) FROM {parent_table}) AS used
FROM (SELECT DISTINCT {child_column} AS v FROM {child_table} WHERE v IS NOT NULL) c
LEFT JOIN (SELECT DISTINCT {parent_column} AS v FROM {parent_table} WHERE v IS NOT NULL) p
    ON c.v = p.v
"""

NUMBERS = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "DOUBLE", "FLOAT", "DECIMAL")
TIMES = ("DATE", "TIMESTAMP", "TIME")
WHOLE = NUMBERS[:5]


@dataclass(frozen=True)
class Relation:
    """``child`` seems to point to ``parent``, both as (table, column)."""

    child: tuple[str, str]
    parent: tuple[str, str]
    found: float  # share of the different values of the child that the parent has
    used: float  # share of the keys of the parent that the child names
    same_name: bool

    @property
    def strong(self) -> bool:
        """Small numbers are in every table of numbers: without the name it is a guess."""
        return self.same_name and self.found == 1


def quoted(name: str) -> str:
    """A name of the source as an identifier, whatever is in it."""
    return '"' + name.replace('"', '""') + '"'


def profile(db: duckdb.DuckDBPyConnection, tables: Iterable[str]) -> list[Row]:
    """One row for each column. ``key`` says that it is unique and never missing."""
    found = []
    for table, column, kind in db.execute(COLUMNS, {"tables": list(tables)}).fetchall():
        name = quoted(column)
        ordered = kind.startswith(NUMBERS + TIMES)
        text = kind == "VARCHAR"
        query = PROFILE.format(
            table=quoted(table),
            column=name,
            low=f"min({name})" if ordered else "NULL",
            high=f"max({name})" if ordered else "NULL",
            shortest=f"min(length({name}))" if text else "NULL",
            longest=f"max(length({name}))" if text else "NULL",
        )
        numbers = rows(db.execute(query))[0]
        key = numbers["rows"] > 0 and numbers["different"] == numbers["rows"]
        found.append({"table": table, "column": column, "type": kind, **numbers, "key": key})
    return found


def relations(
    db: duckdb.DuckDBPyConnection, profiles: list[Row], least_found: float = 0.98
) -> list[Relation]:
    """Columns whose values are nearly all in a key of another table, the best first.

    Only whole numbers and texts: a time or a measurement is no key. A column that is the key
    of its own table is no child.
    """
    usable = [p for p in profiles if p["type"] == "VARCHAR" or p["type"].startswith(WHOLE)]
    result = []
    for child in usable:
        if child["key"] or not child["different"]:
            continue
        for parent in usable:
            text = [p["type"] == "VARCHAR" for p in (child, parent)]
            if not parent["key"] or parent["table"] == child["table"] or text[0] != text[1]:
                continue
            query = INCLUDED.format(
                child_table=quoted(child["table"]),
                child_column=quoted(child["column"]),
                parent_table=quoted(parent["table"]),
                parent_column=quoted(parent["column"]),
            )
            share = rows(db.execute(query))[0]
            if share["found"] >= least_found:
                ends = [(p["table"], p["column"]) for p in (child, parent)]
                same = child["column"].lower() == parent["column"].lower()
                result.append(Relation(ends[0], ends[1], share["found"], share["used"], same))
    return sorted(result, key=lambda r: (not r.strong, r.child, -r.used, r.parent))
