from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dagster import SensorResult, SkipReason, build_sensor_context

from xomtra_ingest import tasks
from xomtra_ingest.__main__ import main
from xomtra_ingest.definitions import build_definitions, restate_after_catchup
from xomtra_ingest.settings import IngestSettings


def test_definitions_load_with_schedules() -> None:
    defs = build_definitions()
    jobs = {j.name for j in defs.resolve_all_job_defs()}
    assert {
        "ingest_hourly",
        "retention_daily",
        "catalog_daily",
        "findings_weekly",
        "history_backfill",
        "silver_restate",
    } <= jobs
    schedules = {s.job_name: s for s in defs.schedules or []}  # type: ignore[union-attr]
    # ADR 108: every 15 minutes in UTC, the local time decided at each tick.
    assert {s.execution_timezone for s in schedules.values()} == {"UTC"}
    assert schedules["catalog_daily"].cron_schedule == "*/15 * * * *"
    assert schedules["findings_weekly"].description == "0 7 * * 1 local"


def test_restate_sensor(monkeypatch: pytest.MonkeyPatch) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    gaps = [(start, start + timedelta(hours=5), 10), (start, start + timedelta(hours=8), 20)]
    monkeypatch.setattr(
        tasks, "pending_gaps", lambda after: [g for g in gaps if g[2] > (after or 0)]
    )

    result = restate_after_catchup(build_sensor_context())
    assert isinstance(result, SensorResult)
    assert result.cursor == "20"
    [request] = result.run_requests or []
    assert request.run_key == "catchup-20"
    config = request.run_config["ops"]["restate_silver"]["config"]
    assert config == {"start": start.isoformat(), "end": (start + timedelta(hours=8)).isoformat()}

    skipped = restate_after_catchup(build_sensor_context(cursor="20"))
    assert isinstance(skipped, SkipReason)


def test_parse_time() -> None:
    assert tasks.parse_time("2026-01-01") == datetime(2026, 1, 1, tzinfo=UTC)
    rel = tasks.parse_time("3d")
    assert abs((datetime.now(UTC) - rel) - timedelta(days=3)) < timedelta(seconds=5)


def test_settings_defaults_and_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XOMTRA_OPS_PG_PASSWORD", "p@ss/word")
    s = IngestSettings()
    assert s.states_retention_days == 365
    assert s.statistics_5min_retention_days == 365
    assert s.statistics_hour_retention_days == 1825
    assert s.ops_pg_uri("dagster").endswith(":p%40ss%2Fword@postgres:5432/dagster")
    with pytest.raises(ValueError, match="not connected"):
        IngestSettings(ha_url="").require_ha()


def test_cli_requires_command() -> None:
    with pytest.raises(SystemExit):
        main([])


def test_catalog_daily_runs_the_isolated_analysis() -> None:
    # One op: the steps run in order in the worker's child process (ADR 125 point 4).
    defs = build_definitions()
    job = defs.resolve_job_def("catalog_daily")
    assert {n.name for n in job.graph.node_defs} == {"analyse_isolated"}


def test_correlation_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    s = IngestSettings()
    assert s.correlation_windows_days == [365, 30]
    assert s.correlation_outside_temp == ""
    monkeypatch.setenv("XOMTRA_CORRELATION_WINDOWS_DAYS", "[30, 90, 30]")
    monkeypatch.setenv("XOMTRA_CORRELATION_OUTSIDE_TEMP", "sensor.outdoor")
    s = IngestSettings()
    assert s.correlation_windows_days == [90, 30]
    assert s.correlation_outside_temp == "sensor.outdoor"
    with pytest.raises(ValueError, match=r"7\.\.1825"):
        IngestSettings(correlation_windows_days=[3])


def test_cli_correlations(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(tasks, "find_correlations", lambda settings: [{"window_days": 30}])
    assert main(["correlations"]) == 0
    assert '"window_days": 30' in capsys.readouterr().out


def test_outside_temperature_off_by_default() -> None:
    assert tasks.sync_outside_temperature(IngestSettings()) == {
        "skipped": "XOMTRA_OPEN_METEO_ENABLED is off"
    }
    with pytest.raises(ValueError, match="https"):
        IngestSettings(open_meteo_url="http://example.org")


def test_cli_anomalies_and_weekly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(tasks, "find_anomalies", lambda settings: {"anomalies": 3})
    monkeypatch.setattr(tasks, "snapshot_findings", lambda settings: {"findings": 5})
    assert main(["anomalies"]) == 0
    assert '"anomalies": 3' in capsys.readouterr().out
    assert main(["findings-weekly"]) == 0
    assert '"findings": 5' in capsys.readouterr().out


def test_anomalies_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Switched off, the part still records its run (ADR 135 point 1): it never reads
    as a stale analysis."""
    recorded: list[str] = []
    lake = object()

    @contextmanager
    def open_lake() -> Iterator[object]:
        yield lake

    def record_done(con: object, *, finding_type: str, **_: object) -> None:
        assert con is lake
        recorded.append(finding_type)

    monkeypatch.setattr(tasks, "open_lake", open_lake)
    monkeypatch.setattr(tasks.correlations, "record_done", record_done)
    assert tasks.find_anomalies(IngestSettings(anomalies_enabled=False)) == {
        "skipped": "XOMTRA_ANOMALIES_ENABLED is off"
    }
    assert recorded == ["anomaly"]


def test_switched_off_anomalies_skip_without_a_lake(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def open_lake() -> Iterator[object]:
        raise OSError("lake down")
        yield  # pragma: no cover

    monkeypatch.setattr(tasks, "open_lake", open_lake)
    assert tasks.find_anomalies(IngestSettings(anomalies_enabled=False)) == {
        "skipped": "XOMTRA_ANOMALIES_ENABLED is off"
    }


def test_label_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    assert IngestSettings().labels.analysis == ["xomtra_no_analysis", "xomtra_no_ingest"]
    monkeypatch.setenv("XOMTRA_LABEL_NO_INGEST", " private ")
    monkeypatch.setenv("XOMTRA_LABEL_NO_ANALYSIS", "skip_analysis")
    labels = IngestSettings().labels
    assert (labels.no_ingest, labels.no_analysis) == ("private", "skip_analysis")
    monkeypatch.setenv("XOMTRA_LABEL_NO_ANALYSIS", "  ")
    with pytest.raises(ValueError, match="label"):
        IngestSettings()


def test_lite_edition_retention_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    s = IngestSettings()
    assert (s.states_retention_days, s.statistics_5min_retention_days) == (90, 90)
    assert s.statistics_hour_retention_days == 5 * 365
    monkeypatch.setenv("XOMTRA_STATES_RETENTION_DAYS", "30")
    assert IngestSettings().states_retention_days == 30
    monkeypatch.delenv("XOMTRA_EDITION")
    monkeypatch.delenv("XOMTRA_STATES_RETENTION_DAYS")
    assert IngestSettings().states_retention_days == 365


def test_stream_waits_for_the_ha_connection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hacore.ha_connection import HAConnection
    from xomtra_ingest.__main__ import wait_for_ha

    answers = [None, None, HAConnection("http://ha:8123", "t", "stored")]

    class Fake:
        invalidated = 0

        def get(self) -> HAConnection | None:
            return answers.pop(0)

        def invalidate(self) -> None:
            Fake.invalidated += 1

    monkeypatch.setattr(IngestSettings, "ha_resolver", lambda self: Fake())
    heartbeat = tmp_path / "hb"
    slept: list[float] = []
    url, token = wait_for_ha(IngestSettings(heartbeat_file=heartbeat), poll=5, sleep=slept.append)
    assert (url, token) == ("http://ha:8123", "t")
    assert slept == [5, 5]
    assert Fake.invalidated == 2
    assert heartbeat.exists()  # healthy while waiting


def test_catalog_on_new_installation_syncs_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """No silver before the first hourly ingest: the catalog runs the sync first."""
    calls: list[str] = []
    silver = iter([False, True])
    monkeypatch.setattr(tasks, "_has_silver_entities", lambda: next(silver))
    monkeypatch.setattr(tasks, "sync_registries", lambda: calls.append("registries"))
    monkeypatch.setattr(tasks, "sync_statistics", lambda s=None: calls.append("statistics"))
    monkeypatch.setattr(tasks, "run_transform", lambda: calls.append("transform"))

    class Profile:
        entities, drift = 3, 0

    class Lake:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_: object) -> None:
            return None

    monkeypatch.setattr(tasks, "open_lake", Lake)
    monkeypatch.setattr(tasks.catalog, "profile", lambda con, window: Profile())
    assert tasks.profile_catalog(IngestSettings()) == {"entities": 3, "drift": 0}
    assert calls == ["registries", "statistics", "transform"]


def test_catalog_without_data_explains(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasks, "_has_silver_entities", lambda: False)
    for name in ("sync_registries", "run_transform"):
        monkeypatch.setattr(tasks, name, lambda: None)
    monkeypatch.setattr(tasks, "sync_statistics", lambda s=None: None)
    with pytest.raises(RuntimeError, match="Home Assistant is connected"):
        tasks.profile_catalog(IngestSettings())


@pytest.mark.parametrize(
    ("zone", "day"),
    [
        ("Europe/Prague", datetime(2026, 3, 29, tzinfo=UTC)),  # 23 hours
        ("Europe/Prague", datetime(2026, 10, 25, tzinfo=UTC)),  # 25 hours
        ("Europe/Prague", datetime(2026, 11, 30, tzinfo=UTC)),
        ("Asia/Kathmandu", datetime(2026, 11, 30, tzinfo=UTC)),  # +5:45
        ("America/New_York", datetime(2026, 11, 1, tzinfo=UTC)),  # end of DST at 02:00
        ("UTC", datetime(2026, 11, 30, tzinfo=UTC)),
    ],
)
def test_daily_jobs_run_once_a_day_at_local_time(
    monkeypatch: pytest.MonkeyPatch, zone: str, day: datetime
) -> None:
    """ADR 108: 15-minute ticks in UTC, the local time decided at each tick (DST, +5:45)."""
    from zoneinfo import ZoneInfo

    from hacore.timezone import Effective
    from xomtra_ingest.definitions import local_time

    monkeypatch.setattr(IngestSettings, "time_zone", lambda _s: Effective(zone, "ha"))
    should = local_time(3, 30)
    ran = []
    for i in range(-8 * 4, 40 * 4):  # the local day lies within these UTC hours
        at = day + timedelta(minutes=15 * i)
        if should(type("Ctx", (), {"scheduled_execution_time": at})()):  # type: ignore[arg-type]
            ran.append(at.astimezone(ZoneInfo(zone)))
    local_days = {t.date() for t in ran}
    assert day.date() in local_days
    assert len(ran) == len(local_days)  # never twice on one local day
    assert all((t.hour, t.minute // 15) == (3, 2) for t in ran)
    weekly = local_time(7, 0, weekday=0)
    monday = datetime(2026, 11, 30, 6, 0, tzinfo=UTC)  # 07:00 in Prague
    monkeypatch.setattr(IngestSettings, "time_zone", lambda _s: Effective("Europe/Prague", "ha"))
    assert weekly(type("Ctx", (), {"scheduled_execution_time": monday})())  # type: ignore[arg-type]
    assert not weekly(  # type: ignore[arg-type]
        type("Ctx", (), {"scheduled_execution_time": monday + timedelta(days=1)})()
    )


def test_the_repeated_hour_at_the_end_of_dst_runs_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """01:30 happens twice in New York on 1 Nov 2026; only the first counts."""
    from hacore.timezone import Effective
    from xomtra_ingest.definitions import local_time

    monkeypatch.setattr(IngestSettings, "time_zone", lambda _s: Effective("America/New_York", "ha"))
    should = local_time(1, 30)
    day = datetime(2026, 11, 1, 4, 0, tzinfo=UTC)  # 00:00 EDT
    ran = [
        at
        for at in (day + timedelta(minutes=15 * i) for i in range(4 * 6))
        if should(type("Ctx", (), {"scheduled_execution_time": at})())  # type: ignore[arg-type]
    ]
    assert ran == [datetime(2026, 11, 1, 5, 30, tzinfo=UTC)]  # 01:30 EDT, not 01:30 EST
