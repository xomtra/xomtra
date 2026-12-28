"""The states of load a (Gate β point 3): how many, in which days, none twice, always the same."""

from __future__ import annotations

import os
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hacore import bronze
from hacore.lake import connect_local, install_extensions

DENSE = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "ci" / "gate_beta_memory_dense.py")
)
NOW = datetime(2026, 6, 3, 12, tzinfo=UTC)
ROWS = 20_000


def load(where: Path) -> tuple[Any, ...]:
    where.mkdir()
    ext_dir = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None
    install_extensions(ext_dir)
    con = connect_local(str(where / "l.ducklake"), f"{where}/data/", extension_dir=ext_dir)
    bronze.ensure_schema(con)
    for day in range(2):
        DENSE["add_day"](con, DENSE["NUMERIC"], day, ROWS, NOW)
        DENSE["add_day"](con, DENSE["OTHER"], day, ROWS, NOW)
    row = con.execute(
        "SELECT count(*), count(DISTINCT (entity_id, last_updated)), min(last_updated), "
        "max(last_updated), count(DISTINCT entity_id) FILTER (entity_id NOT LIKE 'sensor.%'), "
        "bit_xor(hash(entity_id, state, last_updated)) "
        f"FROM {bronze.table(bronze.STATES)}"
    ).fetchone()
    con.close()
    assert row is not None
    return row


def test_the_states_are_complete_unique_and_repeatable(tmp_path: Path) -> None:
    first = load(tmp_path / "1")
    rows, unique, start, end, others, _digest = first
    assert rows == unique == 4 * ROWS
    assert NOW - timedelta(days=2) <= start < end < NOW
    assert others == 400  # 200 binary and 200 select entities
    assert load(tmp_path / "2") == first


def test_load_a_has_the_size_the_criteria_name() -> None:
    assert DENSE["NUMERIC_PER_DAY"] * DENSE["NUMERIC_DAYS"] == 24_000_000
    assert DENSE["OTHER_PER_DAY"] * DENSE["OTHER_DAYS"] == 36_000_000
