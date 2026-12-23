"""A lake for the tests, given to the server the way it wants it: read only and locked."""

from collections.abc import Callable
from pathlib import Path

import duckdb

from xomtra_mcp.data import lockdown


def served(
    path: Path, fill: Callable[[duckdb.DuckDBPyConnection], None]
) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(f"ATTACH '{path}' AS lake")
    fill(con)
    con.execute("DETACH lake")
    con.execute(f"ATTACH '{path}' AS lake (READ_ONLY)")
    lockdown(con, [])
    return con
