"""Independent negative tests of the effective time zone (ADR 108 v2, ADR 104).

Written by another session than the code, from ADR 108 and the public API of
``hacore.timezone`` only: hostile and invalid names from every source (admin GUI,
``XOMTRA_TIMEZONE``, Home Assistant, OS), the order of the sources, a missing Home
Assistant, a change at runtime and a store that fails. Database grants:
``test_negative_timezone_db.py``.
"""

from __future__ import annotations

import itertools
import unicodedata
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from hacore import timezone as tz
from hacore.client import HAClient
from hacore.ha_instance import Identity, MemoryInstanceStore, check, fetch_identity, fingerprint
from hacore.testing import VALID_TOKEN, FakeHA

# Untrusted input: none of these is an IANA time zone name.
HOSTILE = [
    "'; DROP TABLE setup.time_zone_change; --",
    "Europe/Prague'; SELECT pg_sleep(10); --",
    "Europe/Prague' OR '1'='1",
    "$f$; DROP SCHEMA setup CASCADE; $f$",
    "Europe/Prague;rm -rf /",
    "${XOMTRA_TIMEZONE}",
    "{{ 7*7 }}",
    "../../../../etc/passwd",
    "Europe/../../etc/shadow",
    "/etc/localtime",
    "/usr/share/zoneinfo/Europe/Prague",
    "./Europe/Prague",
    "Europe/./Prague",
    "Europe//Prague",
    "Europe\\Prague",
    "C:\\Windows\\System32",
    "Europe",  # a directory of the database, not a zone
    "Europe/Prague\x00",
    "Europe/\x00Prague",
    "Europe/Pra\u200bgue",  # zero-width space
    "\ufeffEurope/Prague",  # byte order mark
    "Europe/Prague\u202e",  # right-to-left override
    "Europe/Pr\u0430gue",  # Cyrillic a
    "Europe/Prague\u2028x",  # line separator
    "Europe/Prague\nInjected log line",
    "E" * 65,
    "Europe/" + "A" * 58,  # 65 characters
    "Europe/Prague" + " " * 10 + "x",
    "x" * 100_000,
    "UTC+5",
    "EST5EDT,M3.2.0,M11.1.0",  # POSIX TZ rule, accepted by Postgres SET, not a name
    "-01:00",
    "%s",
    "%(x)s",
]
NOT_A_STRING: list[object] = [
    None,
    0,
    1.5,
    True,
    b"Europe/Prague",
    ["Europe/Prague"],
    {"tz": "UTC"},
]


@pytest.mark.parametrize("name", HOSTILE)
def test_valid_refuses_hostile_names(name: str) -> None:
    assert tz.valid(name) is None


@pytest.mark.parametrize("name", NOT_A_STRING)
def test_valid_refuses_what_is_not_a_string(name: object) -> None:
    assert tz.valid(name) is None


@pytest.mark.parametrize("name", ["Europe/Prague\n", "  Europe/Prague", "\tEurope/Prague \r\n"])
def test_a_name_never_keeps_whitespace(name: str) -> None:
    assert tz.valid(name) == "Europe/Prague"


def test_valid_names_are_bounded_and_plain() -> None:
    """Whatever passes is short, printable ASCII without path tricks."""
    for name in ("Europe/Prague", "America/Argentina/ComodRivadavia", "Asia/Kathmandu", "UTC"):
        got = tz.valid(name)
        assert got == name
        assert len(got) <= tz.MAX_LENGTH
        assert got.isascii()
        assert got.isprintable()
        assert ".." not in got
        assert not got.startswith(("/", "."))


# ---- order of the sources -------------------------------------------------------------

SOURCES = ("admin", "env", "ha", "os")
ZONES = {
    "admin": "Europe/Prague",
    "env": "America/New_York",
    "ha": "Asia/Tokyo",
    "os": "Europe/Lisbon",
}
STATES = ("missing", "blank", "hostile", "valid")


def _value(source: str, state: str) -> str | None:
    return {
        "missing": None,
        "blank": "   ",
        "hostile": "'; DROP TABLE x; --",
        "valid": ZONES[source],
    }[state]


@pytest.mark.parametrize("states", list(itertools.product(STATES, repeat=4)))
def test_every_combination_takes_the_first_valid_source(states: tuple[str, ...]) -> None:
    """admin → XOMTRA_TIMEZONE → Home Assistant → OS → UTC, for all 256 combinations."""
    values = {s: _value(s, st) for s, st in zip(SOURCES, states, strict=True)}
    got = tz.resolve(**{"os_tz" if k == "os" else k: v for k, v in values.items()})
    expected = next((s for s, st in zip(SOURCES, states, strict=True) if st == "valid"), None)
    if expected is None:
        assert (got.name, got.source) == ("UTC", "fallback")
    else:
        assert (got.name, got.source) == (ZONES[expected], expected)
    # Every hostile source before the winner (or all of them) is reported, nothing else.
    upto = SOURCES.index(expected) if expected else len(SOURCES)
    hostile_before = [
        s for s, st in zip(SOURCES[:upto], states[:upto], strict=True) if st == "hostile"
    ]
    assert len(got.skipped) == len(hostile_before)
    for source, warning in zip(hostile_before, got.skipped, strict=True):
        assert warning.startswith(f"{source}:")


def test_without_home_assistant_and_os_the_fallback_is_utc() -> None:
    got = tz.resolve(admin=None, env=None, ha=None, os_tz=None)
    assert (got.name, got.source, got.skipped) == ("UTC", "fallback", ())


def test_home_assistant_set_to_utc_is_a_choice() -> None:
    """Only the image's UTC counts as fallback; UTC chosen in Home Assistant wins over the OS."""
    got = tz.resolve(admin=None, env=None, ha="UTC", os_tz="Europe/Prague")
    assert (got.name, got.source) == ("UTC", "ha")


def test_explicit_utc_in_the_environment_is_kept() -> None:
    """ADR 108 bod 7: ``XOMTRA_TIMEZONE=UTC`` of an upgraded compose stays UTC."""
    got = tz.resolve(admin=None, env="UTC", ha="Europe/Prague", os_tz="Europe/Prague")
    assert (got.name, got.source) == ("UTC", "env")


@pytest.mark.parametrize("name", HOSTILE)
def test_warnings_cannot_inject_log_lines_or_flood_the_log(name: str) -> None:
    got = tz.resolve(admin=name, env=name, ha=name, os_tz=name)
    assert (got.name, got.source) == ("UTC", "fallback")
    for warning in got.skipped:
        assert len(warning) < 200
        assert "\n" not in warning
        assert "\r" not in warning
        assert "\x00" not in warning
        assert not any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in warning)


# ---- OS -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", ["UTC", "Etc/UTC", ":Etc/UTC", ":UTC", " Etc/UTC ", "Etc/UCT", "Zulu"]
)
def test_the_utc_of_an_image_is_no_choice(value: str, tmp_path: Path) -> None:
    assert tz.os_time_zone({"TZ": value}, tmp_path / "missing") is None


def test_etc_localtime_of_an_image_is_no_choice(tmp_path: Path) -> None:
    target = tmp_path / "usr/share/zoneinfo/Etc/UTC"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"TZif")
    link = tmp_path / "localtime"
    link.symlink_to(target)
    assert tz.os_time_zone({}, link) is None


def test_a_dangling_or_odd_etc_localtime_is_no_time_zone(tmp_path: Path) -> None:
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nowhere")
    assert tz.os_time_zone({}, dangling) is None
    plain = tmp_path / "plain"
    plain.write_bytes(b"not a link into zoneinfo")
    assert tz.os_time_zone({}, plain) is None


@pytest.mark.parametrize(
    "name", ["../../etc/passwd", "'; DROP --", "Europe/Pra\u200bgue", "E" * 500]
)
def test_a_hostile_tz_of_the_process_falls_through(name: str, tmp_path: Path) -> None:
    os_tz = tz.os_time_zone({"TZ": name}, tmp_path / "missing")
    got = tz.resolve(admin=None, env=None, ha=None, os_tz=os_tz)
    assert (got.name, got.source) == ("UTC", "fallback")


def test_a_hostile_link_target_falls_through(tmp_path: Path) -> None:
    target = tmp_path / "zoneinfo" / "Europe" / "Pra\u200bgue"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"TZif")
    link = tmp_path / "localtime"
    link.symlink_to(target)
    got = tz.resolve(admin=None, env=None, ha=None, os_tz=tz.os_time_zone({}, link))
    assert (got.name, got.source) == ("UTC", "fallback")


# ---- resolver: stored values, failures, changes at runtime ------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FlakyStore:
    """A store whose values and failures the test changes."""

    def __init__(self, stored: tz.Stored | None = None) -> None:
        self.stored = stored or tz.Stored()
        self.error: Exception | None = None
        self.reads = 0

    def read(self) -> tz.Stored:
        self.reads += 1
        if self.error is not None:
            raise self.error
        return self.stored


@pytest.mark.parametrize("name", [*HOSTILE[:12], "E" * 65])
def test_hostile_stored_values_are_skipped(name: str) -> None:
    """The database is no trusted source either (setting of the admin GUI, Home Assistant's)."""
    store = tz.MemoryTimeZoneStore(tz.Stored(setting=name, setting_source="admin", ha=name))
    got = tz.Resolver("America/New_York", store, os_tz=lambda: None).get()
    assert (got.name, got.source) == ("America/New_York", "env")
    got = tz.Resolver(None, store, os_tz=lambda: None).get()
    assert (got.name, got.source) == ("UTC", "fallback")
    assert len(got.skipped) == 2


def test_an_unknown_stored_source_does_not_change_the_order() -> None:
    """A setting is a setting whatever its recorded source says."""
    store = tz.MemoryTimeZoneStore(
        tz.Stored(setting="Europe/Prague", setting_source="evil", ha="Asia/Tokyo")
    )
    got = tz.Resolver("America/New_York", store, os_tz=lambda: None).get()
    assert got.name == "Europe/Prague"
    assert got.source in ("admin",)


@pytest.mark.parametrize(
    "error", [tz.StoreError("down"), tz.StoreError("password=secret in a message")]
)
def test_a_store_that_fails_from_the_start_never_breaks_the_caller(error: Exception) -> None:
    store = FlakyStore()
    store.error = error
    got = tz.Resolver("Europe/Prague", store, os_tz=lambda: None, clock=Clock()).get()
    assert (got.name, got.source) == ("Europe/Prague", "env")
    got = tz.Resolver(None, store, os_tz=lambda: None, clock=Clock()).get()
    assert (got.name, got.source) == ("UTC", "fallback")


def test_home_assistant_unreachable_keeps_the_last_known_time_zone() -> None:
    clock = Clock()
    store = FlakyStore(tz.Stored(ha="Europe/Prague"))
    resolver = tz.Resolver(None, store, os_tz=lambda: None, clock=clock)
    assert resolver.get().name == "Europe/Prague"
    store.error = tz.StoreError("database gone")
    clock.now += tz.CACHE_SECONDS + 1
    assert (resolver.get().name, resolver.get().source) == ("Europe/Prague", "ha")


def test_a_change_in_home_assistant_shows_within_ten_minutes_and_is_recorded_once() -> None:
    clock = Clock()
    store = FlakyStore(tz.Stored(ha="Europe/Prague"))
    changes: list[tz.Effective] = []
    resolver = tz.Resolver(None, store, os_tz=lambda: None, clock=clock, on_change=changes.append)
    assert resolver.get().name == "Europe/Prague"
    store.stored = tz.Stored(ha="Asia/Tokyo")
    clock.now += tz.CACHE_SECONDS - 1
    assert resolver.get().name == "Europe/Prague"  # still cached
    clock.now += 2
    assert resolver.get().name == "Asia/Tokyo"  # no restart needed
    for _ in range(5):
        clock.now += tz.CACHE_SECONDS + 1
        assert resolver.get().name == "Asia/Tokyo"
    assert [(c.name, c.source) for c in changes] == [("Europe/Prague", "ha"), ("Asia/Tokyo", "ha")]


def test_a_hostile_change_in_home_assistant_falls_back_and_back() -> None:
    clock = Clock()
    store = FlakyStore(tz.Stored(ha="Europe/Prague"))
    resolver = tz.Resolver(None, store, os_tz=lambda: None, clock=clock)
    assert resolver.get().name == "Europe/Prague"
    store.stored = tz.Stored(ha="'; DROP --")
    clock.now += tz.CACHE_SECONDS + 1
    assert (resolver.get().name, resolver.get().source) == ("UTC", "fallback")
    store.stored = tz.Stored(ha="Europe/Prague")
    clock.now += tz.CACHE_SECONDS + 1
    assert resolver.get().name == "Europe/Prague"


def test_a_value_taken_for_a_run_does_not_change_under_it() -> None:
    """A job takes the time zone once; a later change does not alter what it holds."""
    clock = Clock()
    store = FlakyStore(tz.Stored(ha="Europe/Prague"))
    resolver = tz.Resolver(None, store, os_tz=lambda: None, clock=clock)
    run = resolver.get()
    store.stored = tz.Stored(ha="Asia/Tokyo")
    clock.now += tz.CACHE_SECONDS + 1
    assert resolver.get().name == "Asia/Tokyo"
    assert run.name == "Europe/Prague"
    with pytest.raises(FrozenInstanceError):
        run.name = "Asia/Tokyo"  # type: ignore[misc]


def test_a_failing_recorder_never_breaks_the_reader() -> None:
    def broken(_: tz.Effective) -> None:
        raise tz.StoreError("permission denied for function time_zone_effective")

    store = FlakyStore(tz.Stored(ha="Europe/Prague"))
    resolver = tz.Resolver(None, store, os_tz=lambda: None, clock=Clock(), on_change=broken)
    assert resolver.get().name == "Europe/Prague"


# ---- Home Assistant -----------------------------------------------------------------

HOME = Identity(fingerprint(["dev-1", "ent-1"]), "Home")


async def test_hostile_time_zones_from_home_assistant_are_dropped(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha
    fake.results.update({"config/device_registry/list": [], "config/entity_registry/list": []})
    async with HAClient(url, VALID_TOKEN) as ha:
        for value in [*HOSTILE[:20], 42, None, ["Europe/Prague"], {"name": "UTC"}]:
            fake.results["get_config"] = {"location_name": "Home", "time_zone": value}
            assert (await fetch_identity(ha)).time_zone is None, value
        fake.results["get_config"] = {"location_name": "Home"}  # missing key
        assert (await fetch_identity(ha)).time_zone is None


def test_no_time_zone_from_home_assistant_keeps_the_stored_one() -> None:
    store = MemoryInstanceStore()
    check(
        store,
        Identity(HOME.fingerprint, "Home", time_zone="Europe/Prague"),
        "http://ha:8123",
        by="ingest",
    )
    check(store, HOME, None, by="ingest")
    assert store.bound is not None
    assert store.bound["time_zone"] == "Europe/Prague"


def test_another_instance_never_sets_the_time_zone() -> None:
    store = MemoryInstanceStore()
    check(
        store,
        Identity(HOME.fingerprint, "Home", time_zone="Europe/Prague"),
        "http://ha:8123",
        by="ingest",
    )
    other = Identity(fingerprint(["dev-77"]), "Elsewhere", time_zone="Pacific/Auckland")
    check(store, other, None, by="ingest")
    assert store.bound is not None
    assert store.bound["time_zone"] == "Europe/Prague"
