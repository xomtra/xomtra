"""M06: runs of a bad state, for any entity of any source.

The caller gives a query with the columns ``entity``, ``at_utc``, ``seq`` (the order when two
have the same ``at_utc``) and ``bad``; a row whose ``bad`` is NULL says nothing and is left out.
"""

from typing import Any

import duckdb

Row = dict[str, Any]

EPISODES = """
WITH observed AS (
    SELECT entity, at_utc, seq, bad FROM ({source}) WHERE bad IS NOT NULL
), numbered AS (
    SELECT entity, at_utc, bad,
        count(*) FILTER (WHERE NOT bad) OVER (PARTITION BY entity ORDER BY at_utc, seq)
            AS good_before,
        count(*) FILTER (WHERE NOT bad) OVER (PARTITION BY entity) AS good_ever
    FROM observed
)
SELECT entity, min(at_utc) AS first_at, max(at_utc) AS last_at, count(*) AS length,
    good_before = good_ever AS open
FROM numbered WHERE bad
GROUP BY entity, good_before, good_ever HAVING count(*) >= $min_length
ORDER BY entity, first_at
"""


def rows(result: duckdb.DuckDBPyConnection) -> list[Row]:
    names = [column[0] for column in result.description or []]
    return [dict(zip(names, values, strict=True)) for values in result.fetchall()]


def episodes(
    db: duckdb.DuckDBPyConnection, source: str, min_length: int, **values: Any
) -> list[Row]:
    """Every run of at least ``min_length`` bad observations of an entity.

    ``open`` says that no good one came after it. ``source`` is SQL of our own code, never
    a text from outside; what varies goes to ``values``.
    """
    if min_length < 1:
        raise ValueError("an episode has at least one observation")
    query = EPISODES.format(source=source)
    return rows(db.execute(query, {"min_length": min_length, **values}))
