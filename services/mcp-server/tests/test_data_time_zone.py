"""The MCP tools follow the effective time zone without restart (ADR 108)."""

import duckdb

from hacore import timezone as tz
from xomtra_mcp.data import DataAccess


def test_the_time_zone_of_the_tools_follows_the_resolver() -> None:
    store = tz.MemoryTimeZoneStore(tz.Stored(ha="Europe/Prague"))
    resolver = tz.Resolver(None, store, os_tz=lambda: None, ttl=0)
    data = DataAccess(duckdb.connect(), timezone=lambda: resolver.name)
    assert data.timezone == "Europe/Prague"
    store.stored = tz.Stored(ha="Asia/Tokyo")  # changed in Home Assistant
    assert data.timezone == "Asia/Tokyo"
    assert DataAccess(duckdb.connect(), timezone="UTC").timezone == "UTC"
