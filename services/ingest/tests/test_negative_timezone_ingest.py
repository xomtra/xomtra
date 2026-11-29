"""Independent negative tests of the ingest's time zone (ADR 108 part 1b, ADR 104).

Written by another session than the code, from ADR 108 v2 and the public API: the
one-time upgrade decision (compose without ``XOMTRA_TIMEZONE`` keeps UTC, the add-on
keeps Home Assistant's) and the Dagster schedules, which tick every 15 minutes in UTC
and must run each daily job once on every local day, also across daylight saving time.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import pytest

from hacore import timezone as tz
from hacore.edition import Edition
from xomtra_ingest import settings as settings_module
from xomtra_ingest.settings import IngestSettings

# ---- the upgrade decision ----------------------------------------------------------------


class FakeStore:
    """Stands in for ``PostgresTimeZoneStore``: Home Assistant says Prague, the marker
    is pending; ``fail_upgrade`` calls of ``upgrade`` fail like an unreachable database."""

    fail_upgrade = 0
    instances: ClassVar[list[FakeStore]] = []

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.pending = True
        self.pin: str | None = None
        self.calls: list[bool] = []
        FakeStore.instances.append(self)

    def read(self) -> tz.Stored:
        return tz.Stored(self.pin, "upgrade" if self.pin else None, "Europe/Prague")

    def record(self, effective: tz.Effective, by: str) -> None:
        pass

    def upgrade(self, *, keep_utc: bool, by: str) -> bool:
        self.calls.append(keep_utc)
        if FakeStore.fail_upgrade:
            FakeStore.fail_upgrade -= 1
            raise tz.StoreError("Stored time zone unavailable: connection refused")
        was, self.pending = self.pending, False
        if was and keep_utc is True:
            self.pin = "UTC"
            return True
        return False


@pytest.fixture
def fake_store(monkeypatch: pytest.MonkeyPatch) -> type[FakeStore]:
    monkeypatch.setattr(tz, "_shared", {})
    monkeypatch.setattr(tz, "PostgresTimeZoneStore", FakeStore)
    monkeypatch.setattr(FakeStore, "instances", [])
    monkeypatch.setattr(FakeStore, "fail_upgrade", 0)
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr(tz, "os_time_zone", lambda *a, **k: None)
    return FakeStore


def _settings(edition: Edition, timezone: str) -> IngestSettings:
    return IngestSettings(
        edition=edition,
        timezone=timezone,
        analysis_settings_db="audit",
        ops_pg_password="secret",  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("edition", "env", "keep_utc", "expected"),
    [
        (Edition.FULL, "", True, ("UTC", "upgrade")),
        (Edition.FULL, "   ", True, ("UTC", "upgrade")),  # blank line in .env
        (Edition.FULL, "UTC", False, ("UTC", "env")),  # the old .env line still wins
        (Edition.FULL, "America/New_York", False, ("America/New_York", "env")),
        (Edition.LITE, "", False, ("Europe/Prague", "ha")),  # add-on: as before
    ],
)
def test_the_upgrade_keeps_the_behaviour_of_each_edition(
    fake_store: type[FakeStore],
    edition: Edition,
    env: str,
    keep_utc: bool,
    expected: tuple[str, str],
) -> None:
    found = _settings(edition, env).time_zone()
    assert fake_store.instances[0].calls == [keep_utc]
    assert (found.name, found.source) == expected


def test_the_decision_is_asked_once_per_process(fake_store: type[FakeStore]) -> None:
    s = _settings(Edition.FULL, "")
    for _ in range(5):
        s.time_zone()
        _settings(Edition.FULL, "").time_zone()  # Dagster builds settings at every tick
    assert len(fake_store.instances) == 1
    assert fake_store.instances[0].calls == [True]


def test_without_a_database_nothing_is_decided(fake_store: type[FakeStore]) -> None:
    found = IngestSettings(edition=Edition.FULL, timezone="", analysis_settings_db="").time_zone()
    assert fake_store.instances == []
    assert (found.name, found.source) == ("UTC", "fallback")


@pytest.mark.xfail(
    strict=True,
    reason="finding: when the database is not reachable at the first time_zone() call "
    "(Postgres still starting), the decision is not asked again in that process; once "
    "the database answers, an upgraded compose installation uses Home Assistant's zone "
    "until the next restart pins UTC",
)
def test_an_unreachable_database_at_start_does_not_skip_the_upgrade(
    fake_store: type[FakeStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_store.fail_upgrade = 1
    s = _settings(Edition.FULL, "")
    s.time_zone()
    resolver = settings_module._time_zone_resolver(s)
    resolver.invalidate()  # 10 minutes later, the database is up
    found = s.time_zone()
    assert (found.name, found.source) == ("UTC", "upgrade")


# ---- Dagster schedules across daylight saving time ---------------------------------------


def _runs(
    monkeypatch: pytest.MonkeyPatch, zone: str, hour: int, minute: int, weekday: int | None
) -> dict[date, int]:
    from xomtra_ingest import definitions

    effective = tz.Effective(zone, "ha")
    monkeypatch.setattr(
        definitions, "IngestSettings", lambda: SimpleNamespace(time_zone=lambda: effective)
    )
    should: Any = definitions.local_time(hour, minute, weekday)
    zi = ZoneInfo(zone)
    runs: dict[date, int] = {}
    start = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(366 * 96):
        at = start + timedelta(minutes=15 * i)
        if should(SimpleNamespace(scheduled_execution_time=at)):
            day = at.astimezone(zi).date()
            runs[day] = runs.get(day, 0) + 1
    return runs


def _days(weekday: int | None) -> list[date]:
    days = [date(2026, 1, 2) + timedelta(n) for n in range(360)]
    return days if weekday is None else [d for d in days if d.weekday() == weekday]


JOBS = {"retention_daily": (3, 30, None), "catalog_daily": (4, 15, None), "weekly": (7, 0, 0)}
# DST at 02:00 or earlier, half-hour and 45-minute offsets, a 30-minute DST (Lord Howe),
# southern hemisphere, DST at midnight (Santiago, Havana, Beirut).
ZONES = [
    "UTC",
    "Europe/Prague",
    "Europe/London",
    "America/New_York",
    "America/St_Johns",
    "America/Santiago",
    "America/Havana",
    "Australia/Sydney",
    "Australia/Lord_Howe",
    "Asia/Kathmandu",
    "Asia/Kolkata",
    "Asia/Beirut",
]
# Spring forward over 03:30 local (EET at 03:00, Chatham at 02:45): 03:30 never comes.
GAP_AT_THREE = [
    "Europe/Helsinki",
    "Europe/Athens",
    "Europe/Kyiv",
    "Europe/Chisinau",
    "Pacific/Chatham",
]


@pytest.mark.parametrize("job", sorted(JOBS))
@pytest.mark.parametrize("zone", ZONES)
def test_each_job_runs_once_on_every_local_day(
    monkeypatch: pytest.MonkeyPatch, zone: str, job: str
) -> None:
    hour, minute, weekday = JOBS[job]
    runs = _runs(monkeypatch, zone, hour, minute, weekday)
    assert [d for d in _days(weekday) if runs.get(d) != 1] == []


@pytest.mark.parametrize("job", ["catalog_daily", "weekly"])
@pytest.mark.parametrize("zone", GAP_AT_THREE)
def test_jobs_outside_the_gap_run_there(
    monkeypatch: pytest.MonkeyPatch, zone: str, job: str
) -> None:
    hour, minute, weekday = JOBS[job]
    runs = _runs(monkeypatch, zone, hour, minute, weekday)
    assert [d for d in _days(weekday) if runs.get(d) != 1] == []


@pytest.mark.xfail(
    strict=True,
    reason="finding (low): on the spring-forward day of EET/EEST zones and Chatham the local time "
    "03:30 does not exist, so retention_daily is skipped that day",
)
@pytest.mark.parametrize("zone", GAP_AT_THREE)
def test_retention_runs_on_the_spring_forward_day_too(
    monkeypatch: pytest.MonkeyPatch, zone: str
) -> None:
    runs = _runs(monkeypatch, zone, *JOBS["retention_daily"])
    assert [d for d in _days(None) if runs.get(d) != 1] == []
