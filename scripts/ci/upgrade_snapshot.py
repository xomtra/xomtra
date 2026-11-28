"""What an upgrade must keep (ADR 101): run inside an ingest container, prints JSON.

docker compose exec -T dagster-daemon python - < scripts/ci/upgrade_snapshot.py
"""

import json

from hacore import lake

con = lake.connect(lake.LakeSettings.from_env())


def count(table: str) -> int:
    exists = con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE database_name = 'lake' "
        "AND schema_name || '.' || table_name = ?",
        [table],
    ).fetchone()
    if not exists or not exists[0]:
        return -1
    (n,) = con.execute(f"SELECT count(*) FROM lake.{table}").fetchone()  # noqa: S608
    return int(n)


tables = [
    "bronze.ha_states",
    "bronze.ha_statistics",
    "bronze.ha_registry",
    "catalog.entity",
    "catalog.finding",
    "silver.entities",
    "silver.states",
]
findings = (
    [r[0] for r in con.execute("SELECT finding_id FROM lake.catalog.finding ORDER BY 1").fetchall()]
    if count("catalog.finding") >= 0
    else []
)
version = 0
if count("meta.xomtra_schema") >= 0:
    (version,) = con.execute(
        "SELECT coalesce(max(version), 0) FROM lake.meta.xomtra_schema WHERE component = 'lake'"
    ).fetchone()
print(
    json.dumps(
        {"rows": {t: count(t) for t in tables}, "finding_ids": findings, "lake_version": version}
    )
)
