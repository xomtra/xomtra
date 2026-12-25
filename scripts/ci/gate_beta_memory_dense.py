"""Add the states of a large installation to bronze (Gate β point 3, load A of ADR 164).

    python - <times> < gate_beta_memory_dense.py

Next to the replay household: ``times`` x 24 million numeric states of 1,130 sensors in the
last 30 days, most of them from a few sensors, and ``times`` x 36 million states of 200
binary and 200 select entities in the last 90 days. The same rows on every run (values from
a hash, not from a generator). Run by gate-beta-memory.sh inside the job container.
"""

import sys
from datetime import UTC, datetime, timedelta

import duckdb

from hacore import bronze, lake

NUMERIC_PER_DAY, NUMERIC_ENTITIES, NUMERIC_DAYS = 800_000, 1130, 30
OTHER_PER_DAY, OTHER_DAYS = 400_000, 90
DAY_MS = 86_400_000
# (0, 1) from the row and the day; ``k`` keeps the draws of one row independent.
U = "(hash(i, {day}, {k}) % 1000003) / 1000003.0"

NUMERIC = (
    "SELECT 'sensor.dense_' || (pow({u1}, 3) * {entities})::INTEGER AS entity_id, "
    "printf('%.3f', {u2} * 5000) AS state, i FROM range({rows}) t(i)"
)
OTHER = (
    "SELECT CASE WHEN e < 200 THEN 'binary_sensor.dense_' || e ELSE 'select.dense_' || e END "
    "AS entity_id, CASE WHEN r > 0.999 THEN 'unavailable' "
    "WHEN e < 200 THEN CASE WHEN r < 0.5 THEN 'on' ELSE 'off' END "
    "ELSE 'mode_' || floor(r * 5)::INTEGER END AS state, i "
    "FROM (SELECT i, floor({u1} * 400)::INTEGER AS e, {u2} AS r FROM range({rows}) t(i))"
)


def add_day(
    con: duckdb.DuckDBPyConnection, rows_sql: str, day: int, rows: int, now: datetime
) -> None:
    """One day of states, ``day`` days back, spread evenly over it."""
    sql = rows_sql.format(
        rows=rows,
        entities=NUMERIC_ENTITIES - 1,
        u1=U.format(day=day, k=1),
        u2=U.format(day=day, k=2),
    )
    con.execute(
        f"INSERT INTO {bronze.table(bronze.STATES)} "  # noqa: S608 - constants and numbers
        "SELECT entity_id, state, '{}', ts, ts, NULL, 'history', now() FROM ("
        f"SELECT entity_id, state, $start + to_milliseconds((i * 104729) % {DAY_MS}) AS ts "
        f"FROM ({sql})) ORDER BY ts",
        {"start": now - timedelta(days=day + 1)},
    )


def main(times: int) -> None:
    con = lake.connect(lake.LakeSettings.from_env())
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    for day in range(OTHER_DAYS):
        add_day(con, OTHER, day, times * OTHER_PER_DAY, now)
        if day < NUMERIC_DAYS:
            add_day(con, NUMERIC, day, times * NUMERIC_PER_DAY, now)
    numeric = times * NUMERIC_PER_DAY * NUMERIC_DAYS
    print(f"dense states written: {numeric} numeric, {times * OTHER_PER_DAY * OTHER_DAYS} other")


if __name__ == "__main__":
    main(int(sys.argv[1]))
