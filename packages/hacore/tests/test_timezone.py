"""Effective time zone (ADR 108)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from hacore import timezone as tz
from hacore.client import HAClient
from hacore.ha_instance import Identity, MemoryInstanceStore, check, fetch_identity, fingerprint
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA


def test_valid_accepts_only_iana_names() -> None:
    assert tz.valid("Europe/Prague") == "Europe/Prague"
    assert tz.valid(" Asia/Kathmandu ") == "Asia/Kathmandu"
    for bad in (None, 42, "", "  ", "Mars/Base", "../etc/passwd", "/etc/localtime", "x" * 65):
        assert tz.valid(bad) is None


@pytest.mark.parametrize(
    ("admin", "env", "ha", "os_tz", "expected"),
    [
        (
            "America/New_York",
            "Europe/Berlin",
            "Europe/Prague",
            "Asia/Tokyo",
            ("America/New_York", "admin"),
        ),
        (None, "Europe/Berlin", "Europe/Prague", "Asia/Tokyo", ("Europe/Berlin", "env")),
        (None, "", "Europe/Prague", "Asia/Tokyo", ("Europe/Prague", "ha")),
        (None, None, None, "Asia/Tokyo", ("Asia/Tokyo", "os")),
        (None, None, None, None, ("UTC", "fallback")),
    ],
)
def test_first_valid_source_wins(
    admin: str | None, env: str | None, ha: str | None, os_tz: str | None, expected: tuple[str, str]
) -> None:
    found = tz.resolve(admin=admin, env=env, ha=ha, os_tz=os_tz)
    assert (found.name, found.source) == expected
    assert found.skipped == ()


def test_invalid_sources_are_skipped_with_a_warning() -> None:
    found = tz.resolve(admin="Nowhere/Land", env="CET+1", ha="Europe/Prague", os_tz=None)
    assert (found.name, found.source) == ("Europe/Prague", "ha")
    assert [w.split(":")[0] for w in found.skipped] == ["admin", "env"]
    found = tz.resolve(admin=None, env="bogus", ha=None, os_tz=None)
    assert (found.name, found.source) == ("UTC", "fallback")


def test_os_time_zone(tmp_path: Path) -> None:
    zones = tmp_path / "usr/share/zoneinfo"
    (zones / "Europe").mkdir(parents=True)
    (zones / "Europe/Prague").write_bytes(b"")
    (zones / "Etc").mkdir()
    (zones / "Etc/UTC").write_bytes(b"")
    link = tmp_path / "localtime"
    assert tz.os_time_zone({"TZ": ":Europe/Vienna"}, link) == "Europe/Vienna"
    assert tz.os_time_zone({}, link) is None  # no /etc/localtime
    link.symlink_to(zones / "Europe/Prague")
    assert tz.os_time_zone({}, link) == "Europe/Prague"
    link.unlink()
    link.symlink_to(zones / "Etc/UTC")
    # The UTC of a container image is no choice: Home Assistant's would be hidden by it.
    assert tz.os_time_zone({}, link) is None
    assert tz.os_time_zone({"TZ": "UTC"}, link) is None
    (zones / "posix/Europe").mkdir(parents=True)
    (zones / "posix/Europe/Prague").write_bytes(b"")
    link.unlink()
    link.symlink_to(zones / "posix/Europe/Prague")
    # The same zone under posix/ is named as Postgres knows it.
    assert tz.os_time_zone({}, link) == "Europe/Prague"


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_resolver_caches_and_follows_a_change_without_restart() -> None:
    store = tz.MemoryTimeZoneStore()
    clock = Clock()
    changes: list[tuple[str, str]] = []
    r = tz.Resolver(
        "",
        store,
        os_tz=lambda: None,
        clock=clock,
        on_change=lambda e: changes.append((e.name, e.source)),
    )
    assert (r.get().name, r.get().source) == ("UTC", "fallback")
    # Home Assistant connected: seen after the cache (10 minutes), no restart.
    store.stored = tz.Stored(ha="Europe/Prague")
    clock.now = 599
    assert r.name == "UTC"
    clock.now = 601
    assert r.name == "Europe/Prague"
    assert str(r.zone) == "Europe/Prague"
    clock.now = 1300
    r.get()
    # Recorded once per change, not on every read.
    assert changes == [("UTC", "fallback"), ("Europe/Prague", "ha")]


def test_resolver_keeps_the_last_values_when_the_store_fails() -> None:
    store = tz.MemoryTimeZoneStore(tz.Stored(ha="Europe/Prague"))
    clock = Clock()
    r = tz.Resolver(None, store, os_tz=lambda: None, clock=clock)
    assert r.name == "Europe/Prague"
    store.fail = True
    clock.now = 1000
    assert r.name == "Europe/Prague"
    r.invalidate()
    assert r.name == "Europe/Prague"


def test_resolver_retries_soon_before_the_first_read() -> None:
    """An unreachable database at startup does not hold UTC for 10 minutes."""
    store = tz.MemoryTimeZoneStore(tz.Stored(ha="Europe/Prague"), fail=True)
    clock = Clock()
    r = tz.Resolver(None, store, os_tz=lambda: None, clock=clock)
    assert r.get().source == "fallback"
    store.fail = False
    clock.now = tz.RETRY_SECONDS - 1
    assert r.name == "UTC"
    clock.now = tz.RETRY_SECONDS + 1
    assert r.name == "Europe/Prague"


def test_a_change_not_recorded_is_recorded_at_the_next_read() -> None:
    store = tz.MemoryTimeZoneStore(tz.Stored(ha="Europe/Prague"))
    clock = Clock()
    attempts: list[str] = []

    def record(e: tz.Effective) -> None:
        attempts.append(e.name)
        if len(attempts) == 1:
            raise tz.StoreError("down")

    r = tz.Resolver(None, store, os_tz=lambda: None, clock=clock, on_change=record)
    r.get()
    clock.now = 700
    r.get()
    clock.now = 1400
    r.get()
    assert attempts == ["Europe/Prague", "Europe/Prague"]


def test_resolver_without_store_uses_env_and_os() -> None:
    assert tz.Resolver("Europe/Berlin", None, os_tz=lambda: "Asia/Tokyo").get().source == "env"
    assert tz.Resolver(None, None, os_tz=lambda: "Asia/Tokyo").get().source == "os"
    assert tz.Resolver("bogus", None, os_tz=lambda: None).get().source == "fallback"


def test_one_shared_resolver_per_process_and_source() -> None:
    a = tz.shared("Europe/Berlin", None)
    assert tz.shared("Europe/Berlin", None) is a
    assert tz.shared("", None) is not a
    assert tz.shared("Europe/Berlin", None, recorder="ingest") is not a
    assert a.get().source == "env"


HOME = Identity(fingerprint(["dev-1", "ent-1"]), "Home")
CABIN = Identity(fingerprint(["dev-9"]), "Cabin")


def test_time_zone_of_the_bound_instance_is_stored() -> None:
    """Home Assistant's time zone goes with the instance check, never another's."""
    store = MemoryInstanceStore()
    check(store, replace(HOME, time_zone="Europe/Prague"), "http://ha:8123", by="ingest")
    assert store.bound is not None
    assert store.bound["time_zone"] == "Europe/Prague"
    check(store, replace(HOME, time_zone="Europe/Vienna"), None, by="ingest")
    assert store.bound["time_zone"] == "Europe/Vienna"
    check(store, replace(CABIN, time_zone="America/New_York"), None, by="ingest")
    assert store.bound["time_zone"] == "Europe/Vienna"
    check(store, HOME, None, by="ingest")  # none known: the stored one stays
    assert store.bound["time_zone"] == "Europe/Vienna"


async def test_time_zone_from_home_assistant_is_validated(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results.update(
        {
            "get_config": {"location_name": "Home", "time_zone": "Europe/Prague"},
            "config/device_registry/list": [],
            "config/entity_registry/list": [],
        }
    )
    async with HAClient(url, VALID_TOKEN) as ha:
        assert (await fetch_identity(ha)).time_zone == "Europe/Prague"
        # Untrusted: a value that is no IANA name is dropped.
        fake.results["get_config"] = {"location_name": "Home", "time_zone": "'; DROP --"}
        assert (await fetch_identity(ha)).time_zone is None


def test_the_upgrade_pin_ranks_below_the_environment() -> None:
    """ADR 108: an upgraded compose stays on UTC, but XOMTRA_TIMEZONE still wins."""
    store = tz.MemoryTimeZoneStore(tz.Stored("UTC", "upgrade", "Europe/Prague"))
    pinned = tz.Resolver("", store, os_tz=lambda: None).get()
    assert (pinned.name, pinned.source) == ("UTC", "upgrade")
    env = tz.Resolver("Europe/Berlin", store, os_tz=lambda: None).get()
    assert (env.name, env.source) == ("Europe/Berlin", "env")
    store.stored = tz.Stored("Asia/Tokyo", "admin", "Europe/Prague")
    chosen = tz.Resolver("Europe/Berlin", store, os_tz=lambda: None).get()
    assert (chosen.name, chosen.source) == ("Asia/Tokyo", "admin")
