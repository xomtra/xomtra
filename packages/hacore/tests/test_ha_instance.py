"""The Home Assistant instance the data belong to (ADR 096)."""

from pathlib import Path

import duckdb
import pytest

from hacore import bronze
from hacore.client import HAClient
from hacore.ha_instance import (
    DataResetError,
    Identity,
    InstanceGate,
    InstanceMismatchError,
    MemoryInstanceStore,
    check,
    digest,
    fetch_identity,
    fingerprint,
    lake_fingerprint,
    same_instance,
    sample,
    verify_connection,
)
from hacore.lake import ensure_meta, wipe
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

HOME = Identity(fingerprint(["dev-a", "dev-b", "ent-1", "ent-2"]), "Home", "2026.11.0")
# The same instance a while later: a device gone, an entity added.
HOME_LATER = Identity(fingerprint(["dev-a", "ent-1", "ent-2", "ent-3"]), "Home", "2026.12.0")
CABIN = Identity(fingerprint(["dev-x", "ent-9"]), "Cabin", "2026.11.0")


def test_fingerprints_are_salted_and_compared_by_overlap() -> None:
    assert digest("dev-a") != "dev-a"
    assert len(digest("dev-a")) == 16
    assert fingerprint(["", "dev-a"]) == {digest("dev-a")}
    assert same_instance(HOME.sample, HOME_LATER.fingerprint)
    assert not same_instance(HOME.sample, CABIN.fingerprint)
    # Nothing to compare: an instance without devices and entities.
    assert same_instance([], CABIN.fingerprint)
    many = fingerprint(f"id-{i}" for i in range(1000))
    assert sample(many) == sorted(many)[:256]


def test_first_connection_binds_then_checks() -> None:
    store = MemoryInstanceStore()
    first = check(store, HOME, "http://ha:8123", by="ingest")
    assert first.status == "bound"
    assert first.ok
    assert store.bound is not None
    assert store.bound["origin"] == "connect"
    again = check(store, HOME_LATER, "http://ha:8123", by="ingest")
    assert again.status == "same"
    assert again.instance_id == first.instance_id
    # The stored fingerprint follows the instance.
    assert store.bound["fingerprint"] == HOME_LATER.sample


def test_another_instance_is_refused_and_recorded() -> None:
    store = MemoryInstanceStore()
    check(store, HOME, "http://ha:8123", by="ingest")
    other = check(store, CABIN, "http://cabin:8123", by="ingest")
    assert other.status == "other"
    assert not other.ok
    assert store.conflicts[-1]["location_name"] == "Cabin"
    assert store.state().conflict_at is not None
    # Offered only (the setup page): nothing recorded.
    quiet = MemoryInstanceStore()
    check(quiet, HOME, None, by="admin")
    assert check(quiet, CABIN, None, by="admin", record_conflict=False).status == "other"
    assert quiet.conflicts == []


def test_existing_data_without_binding_use_the_lake_fingerprint() -> None:
    # Installed before ADR 096: the lake has the registries of its instance.
    store = MemoryInstanceStore()
    migrated = check(store, HOME_LATER, None, by="ingest", lake_fp=lambda: HOME.fingerprint)
    assert migrated.status == "bound"
    assert store.bound is not None
    assert store.bound["origin"] == "migration"

    store = MemoryInstanceStore()
    other = check(store, CABIN, "http://cabin", by="ingest", lake_fp=lambda: HOME.fingerprint)
    assert other.status == "other"
    assert store.bound is not None
    assert store.bound["origin"] == "lake"
    assert store.bound["fingerprint"] == HOME.sample

    # An empty lake: the first connection binds.
    store = MemoryInstanceStore()
    assert check(store, CABIN, None, by="ingest", lake_fp=frozenset).status == "bound"


def test_nothing_binds_while_a_reset_runs() -> None:
    store = MemoryInstanceStore(resetting=True)
    assert check(store, HOME, None, by="ingest").status == "resetting"
    assert store.bound is None


def test_gate_stops_writers_when_the_instance_changes() -> None:
    store = MemoryInstanceStore()
    now = [0.0]
    gate = InstanceGate(store, by="ingest", ttl=10, clock=lambda: now[0])
    assert not gate.may_write()  # not verified yet
    assert gate.verify(HOME, None).ok
    assert gate.may_write()
    store.resetting = True
    assert gate.may_write()  # cached
    now[0] = 11
    assert not gate.may_write()
    assert gate.resetting()
    # Reset to another instance: the old connection may not write any more.
    store.resetting = False
    store.bound = None
    store.bind(CABIN, None, "connect", "admin")
    now[0] = 22
    assert not gate.may_write()
    assert not gate.verify(HOME, None).ok
    assert gate.verify(CABIN, None).ok
    assert gate.may_write()
    assert InstanceGate(None, by="ingest").may_write()


async def test_identity_from_a_non_admin_connection(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results.update(
        {
            "get_config": {"location_name": "Home", "version": "2026.11.0"},
            "config/device_registry/list": [{"id": "dev-a"}, {"id": "dev-b"}],
            "config/entity_registry/list": [{"id": "ent-1", "entity_id": "sensor.x"}],
        }
    )
    async with HAClient(url, VALID_TOKEN) as ha:
        identity = await fetch_identity(ha)
        assert identity == Identity(fingerprint(["dev-a", "dev-b", "ent-1"]), "Home", "2026.11.0")
        store = MemoryInstanceStore()
        store.bind(CABIN, None, "connect", "admin")
        with pytest.raises(InstanceMismatchError):
            await verify_connection(InstanceGate(store, by="ingest"), ha, url)
        store.resetting = True
        with pytest.raises(DataResetError):
            await verify_connection(InstanceGate(store, by="ingest"), ha, url)


def test_lake_fingerprint_and_wipe(lake: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    assert lake_fingerprint(lake) == frozenset()
    bronze.write_registry(lake, "devices", [{"id": "dev-a"}], source="t")
    bronze.write_registry(lake, "entities", [{"id": "ent-1", "entity_id": "sensor.x"}], source="t")
    bronze.write_registry(lake, "areas", [{"area_id": "kitchen"}], source="t")
    assert lake_fingerprint(lake) == fingerprint(["dev-a", "ent-1"])
    lake.execute("CREATE VIEW lake.bronze.v AS SELECT * FROM lake.bronze.ha_registry")

    assert list((tmp_path / "data").rglob("*.parquet"))
    result = wipe(lake)
    assert result["tables"] >= 4
    assert result["views"] == 1
    remaining = lake.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE database_name = 'lake'"
    ).fetchone()
    assert remaining == (0,)
    # DuckLake deleted the data files itself (object storage works the same).
    assert not list((tmp_path / "data").rglob("*.parquet"))
    ensure_meta(lake)
    bronze.ensure_schema(lake)
    assert lake_fingerprint(lake) == frozenset()
