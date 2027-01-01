import logging
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlmesh.utils import CompletionStatus

from hacore import bronze, ingest
from hacore import catalog as entity_catalog
from hacore.history import StateRow, StatisticRow, iso_to_us
from hacore.lake import LAKE_ALIAS, LakeSettings, connect_local, install_extensions, wipe
from xomtra_ingest import transform

EXT = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None


def us(dt: datetime) -> int:
    return iso_to_us(dt.isoformat())


@pytest.fixture
def lake_paths(tmp_path: Path) -> tuple[str, str, str]:
    install_extensions(EXT)
    return str(tmp_path / "c.ducklake"), str(tmp_path / "data") + "/", str(tmp_path / "s.db")


def seed(catalog: str, data: str) -> None:
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    t1, t2 = now - timedelta(hours=5), now - timedelta(hours=4)
    con = connect_local(catalog, data, extension_dir=EXT)
    try:
        bronze.ensure_schema(con)
        bronze.write_states(
            con,
            [
                StateRow("sensor.t", "21.5", {"unit_of_measurement": "°C"}, us(t1), us(t1)),
                StateRow("sensor.t", "unavailable", None, us(t2), us(t2)),
            ],
            source="t",
        )
        bronze.write_statistics(
            con, [StatisticRow("sensor.t", "hour", us(t1), mean=21.0)], source="t"
        )
        bronze.write_registry(
            con, "areas", [{"area_id": "kitchen", "name": "Kitchen", "floor_id": "g"}], source="t"
        )
        bronze.write_registry(con, "floors", [{"floor_id": "g", "name": "Ground"}], source="t")
        bronze.write_registry(
            con, "devices", [{"id": "d1", "area_id": "kitchen", "labels": ["x"]}], source="t"
        )
        bronze.write_registry(
            con,
            "entities",
            [{"id": "e1", "entity_id": "sensor.t", "device_id": "d1", "labels": ["y"]}],
            source="t",
        )
        bronze.write_registry(
            con,
            "entity_attributes",
            [{"entity_id": "sensor.t", "unit_of_measurement": "°C", "device_class": "temperature"}],
            source="t",
        )
        bronze.write_registry(con, "statistics_meta", [{"statistic_id": "sensor.t"}], source="t")
    finally:
        con.close()


def test_silver_models_build_on_ducklake(lake_paths: tuple[str, str, str]) -> None:
    catalog, data, state = lake_paths
    seed(catalog, data)
    config = transform.local_config(catalog, data, state, EXT)
    result = transform.apply_and_run(config)
    assert result.applied
    now = datetime.now(UTC)
    transform.restate(now - timedelta(days=1), now, config)

    con = connect_local(catalog, data, extension_dir=EXT)
    try:
        states = con.execute(
            "SELECT state, state_value, is_missing FROM lake.silver.states ORDER BY last_updated"
        ).fetchall()
        assert states == [("21.5", 21.5, False), ("unavailable", None, True)]
        entity = con.execute(
            "SELECT area_name, floor_name, unit_of_measurement, device_class, has_statistics, "
            "list_sort(label_ids) FROM lake.silver.entities WHERE entity_id = 'sensor.t'"
        ).fetchone()
        assert entity == ("Kitchen", "Ground", "°C", "temperature", True, ["x", "y"])
        assert con.execute("SELECT count(*) FROM lake.silver.statistics").fetchone() == (1,)
        # Coarse partitions, never one per timestamp (the SQLMesh default for the time
        # column, which produced a directory per row on a real installation).
        partitions = {
            row[0]: row[1]
            for row in con.execute(
                "SELECT t.table_name, string_agg(c.column_name || ':' || p.transform, ',') "
                "FROM __ducklake_metadata_lake.ducklake_partition_column p "
                "JOIN __ducklake_metadata_lake.ducklake_table t USING (table_id) "
                "JOIN __ducklake_metadata_lake.ducklake_column c "
                "  ON c.table_id = p.table_id AND c.column_id = p.column_id "
                "WHERE t.end_snapshot IS NULL AND c.end_snapshot IS NULL "
                "  AND t.table_name LIKE 'silver__%' GROUP BY ALL"
            ).fetchall()
        }
        timestamp_identity = ("last_updated:identity", "period_start:identity")
        assert not any(t in v for v in partitions.values() for t in timestamp_identity), partitions
        assert any(k.startswith("silver__states__") for k in partitions), partitions

        # The catalog profile runs on the real silver views (column names and types).
        profiled = entity_catalog.profile(con)
        assert profiled.entities == 1
        kind = con.execute(
            "SELECT kind, area_name, statistics_unit FROM lake.catalog.entity"
        ).fetchone()
        assert kind == ("measurement", "Kitchen", None)
    finally:
        con.close()


def test_transform_recovers_after_the_lake_was_wiped(lake_paths: tuple[str, str, str]) -> None:
    """ADR 096: a reset drops the lake but not SQLMesh's state (Postgres); the next run
    starts the state anew instead of failing on tables that are gone."""
    catalog, data, state = lake_paths
    seed(catalog, data)
    config = transform.local_config(catalog, data, state, EXT)
    transform.apply_and_run(config)
    con = connect_local(catalog, data, extension_dir=EXT)
    try:
        wipe(con)
    finally:
        con.close()
    seed(catalog, data)
    result = transform.apply_and_run(config)
    assert result.applied
    con = connect_local(catalog, data, extension_dir=EXT)
    try:
        assert con.execute("SELECT count(*) FROM lake.silver.statistics").fetchone() == (1,)
    finally:
        con.close()


def test_catalog_secret_pre_escapes_and_hides_the_password() -> None:
    settings = LakeSettings(
        pg_host="db",
        pg_db="duck lake",
        pg_user="u'x",
        pg_password="p'@:/w",
        s3_endpoint="s3:8333",
        s3_access_key="a",
        s3_secret_key="s'k",
        s3_bucket="b",
    )
    conn = transform.lake_connection(settings)
    assert isinstance(conn.secrets, dict)
    # The catalog credentials live in a secret, not in the ATTACH path (N467-6).
    assert conn.catalogs[LAKE_ALIAS].path == "xomtra_lake"
    catalog = conn.secrets["xomtra_catalog"]
    assert catalog["user"] == "u''x"  # pre-escaped: SQLMesh wraps every value in quotes
    assert catalog["password"] == "p''@:/w"
    assert conn.secrets["xomtra_s3"]["secret"] == "s''k"


def test_local_lake_has_no_s3_secret() -> None:
    settings = LakeSettings(
        pg_host="db", pg_db="ducklake", pg_user="u", pg_password="p", local_data_path="/data/lake"
    )
    conn = transform.lake_connection(settings)
    # The catalog secrets are always there; only the S3 secret is omitted for a local lake.
    assert set(conn.secrets) == {"xomtra_catalog", "xomtra_lake"}
    assert conn.secrets["xomtra_lake"]["data_path"] == "/data/lake/"
    assert conn.catalogs[LAKE_ALIAS].data_path is None


class FakeContext:
    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self.execution_time: datetime | None = None

    def run(self, *, execution_time: datetime) -> CompletionStatus:
        self.execution_time = execution_time
        if not self.fail:
            return CompletionStatus.SUCCESS
        error = RuntimeError("Execution failed for node silver.entities")
        error.__cause__ = ValueError("audit unique_values failed")
        logging.getLogger("sqlmesh.core.scheduler").info(str(error), exc_info=error)
        return CompletionStatus.FAILURE


def test_run_failure_names_the_model_and_the_cause() -> None:
    when = datetime(2026, 11, 25, 17, 0, tzinfo=UTC)
    ctx = FakeContext(fail=True)
    with pytest.raises(transform.TransformError, match=r"silver\.entities.*audit unique_values"):
        transform._run(ctx, when)  # type: ignore[arg-type]
    assert ctx.execution_time == when
    log = logging.getLogger("sqlmesh.core.scheduler")
    assert not log.handlers
    ok = FakeContext(fail=False)
    assert transform._run(ok, when) is CompletionStatus.SUCCESS  # type: ignore[arg-type]


async def test_statistics_after_a_long_outage_reach_silver(
    lake_paths: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """RM-073: Home Assistant was off for 21 hours while the hourly runs went on. The stream
    has caught up and silver was restated before the next hourly sync reads the statistics."""
    catalog, data, state = lake_paths
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    outage = now - timedelta(hours=21)
    hours = [outage + timedelta(hours=i) for i in range(-3, 21)]

    async def ids(_client: object) -> list[dict[str, str]]:
        return [{"statistic_id": "sensor.t"}]

    async def rows(
        _client: object, begin: datetime, end: datetime, *_a: object, **_k: object
    ) -> AsyncIterator[list[StatisticRow]]:
        yield [StatisticRow("sensor.t", "hour", us(h), sum=1.0) for h in hours if begin <= h < end]

    monkeypatch.setattr(ingest, "list_statistic_ids", ids)
    monkeypatch.setattr(ingest, "iter_statistics", rows)
    config = transform.local_config(catalog, data, state, EXT)
    ha: Any = object()

    async def sync(end: datetime) -> list[tuple[datetime, datetime, int]]:
        con = connect_local(catalog, data, extension_dir=EXT)
        try:
            bronze.ensure_schema(con)
            await ingest.sync_statistics(ha, con, periods=("hour",), end=end, exclude=())
            return bronze.gaps_since(con, None)
        finally:
            con.close()

    def missing() -> list[datetime]:
        con = connect_local(catalog, data, extension_dir=EXT)
        try:
            found = con.execute("SELECT period_start FROM lake.silver.statistics").fetchall()
        finally:
            con.close()
        return sorted(set(hours) - {r[0].astimezone(UTC) for r in found})

    assert await sync(outage) == []
    transform.apply_and_run(config)  # the hours of the outage are processed, empty
    assert missing() == hours[3:]
    transform.restate(outage, now, config)  # after the catch-up of the states

    gaps = await sync(now)
    with monkeypatch.context() as later:
        clock = type("Clock", (datetime,), {"now": lambda _tz: now + timedelta(hours=1)})
        later.setattr(transform, "datetime", clock)
        transform.apply_and_run(config)
    assert missing() == hours[3:-6]  # out of reach of the lookback of silver.statistics

    [(start, end, _)] = gaps
    transform.restate(start, end, config)
    assert missing() == []
