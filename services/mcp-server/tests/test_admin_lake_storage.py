"""Overview: space the lake keeps besides the current data (files of old snapshots,
files awaiting deletion)."""

import duckdb

from xomtra_mcp.admin import status
from xomtra_mcp.data import DataAccess


def test_overview_counts_old_snapshot_bytes_and_awaiting_files(data: DataAccess) -> None:
    lake = status.lake_overview(data)
    with data.trusted_cursor() as cur:
        row = cur.execute(
            "SELECT (SELECT count(*) FROM __ducklake_metadata_lake"
            ".ducklake_files_scheduled_for_deletion), "
            "(SELECT sum(file_size_bytes) FROM __ducklake_metadata_lake.ducklake_data_file) "
            "+ (SELECT coalesce(sum(file_size_bytes), 0) "
            "FROM __ducklake_metadata_lake.ducklake_delete_file)"
        ).fetchone()
    assert row is not None
    assert lake["files_awaiting_deletion"] == row[0]
    assert lake["lake_bytes"] > 0
    assert lake["old_snapshot_bytes"] == max(int(row[1]) - int(lake["lake_bytes"]), 0)


def test_storage_is_hidden_when_the_catalog_cannot_be_read() -> None:
    con = duckdb.connect()  # no DuckLake catalog attached
    try:
        assert status._storage(con.cursor()) == (None, None)
    finally:
        con.close()
