"""The job processes take the limit of their container into account (ADR 125 point 3):
the budget of the analysis, the limit of the worker's analysis process and the DuckDB
limit that ``open_lake`` connects with."""

from __future__ import annotations

import inspect
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from hacore import lake, memory
from xomtra_ingest import tasks, worker
from xomtra_ingest.settings import IngestSettings


def limit(monkeypatch: pytest.MonkeyPatch, mib: int | None) -> None:
    monkeypatch.setattr(memory, "cgroup_limit_mib", lambda *_: mib)
    monkeypatch.delenv(memory.RESERVE_ENV, raising=False)


def test_correlation_windows_take_the_container_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(memory.RESERVE_ENV, raising=False)
    full = IngestSettings(edition="full")
    _, choice = tasks.correlation_windows(full, 80, 16384)
    assert choice.budget_mib == 2048
    _, choice = tasks.correlation_windows(full, 80, 16384, cgroup_mib=3584)
    assert choice.budget_mib == 2048  # the compose default (3584m): unchanged
    _, choice = tasks.correlation_windows(full, 80, 16384, cgroup_mib=3072)
    assert choice.budget_mib == 1536  # 3 GB less the measured reserve of 1536


def test_worker_analysis_limit_takes_the_container_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks.analysis_window, "mem_total_mib", lambda *_: 16384)
    limit(monkeypatch, None)
    lite = IngestSettings(edition="lite")
    assert tasks.analysis_memory_limit_mib(lite, stored=False) == 1024
    limit(monkeypatch, 1344)
    assert tasks.analysis_memory_limit_mib(lite, stored=False) == 512  # less 832


def test_open_lake_connects_with_the_capped_duckdb_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = lake.LakeSettings(
        pg_host="db",
        pg_db="d",
        pg_user="u",
        pg_password="p",
        local_data_path="/data/lake",
        memory_limit="2GB",
    )
    monkeypatch.setattr(lake.LakeSettings, "from_env", staticmethod(lambda *_: base))
    monkeypatch.setenv("XOMTRA_EDITION", "full")
    limit(monkeypatch, 3584)
    assert tasks.job_lake_settings() is base  # nothing to lower
    limit(monkeypatch, 2560)
    assert tasks.job_lake_settings().memory_limit == "1024MiB"

    seen: list[Any] = []

    class Gate:
        def resetting(self) -> bool:
            return False

    def connect(settings: lake.LakeSettings, **_: Any) -> Any:
        seen.append(settings)
        raise RuntimeError("stop after connect")

    monkeypatch.setattr(tasks, "instance_gate", Gate)
    monkeypatch.setattr(tasks.lake, "connect", connect)
    with pytest.raises(RuntimeError, match="stop after connect"), tasks.open_lake():
        pass
    assert seen[0].memory_limit == "1024MiB"


def test_sqlmesh_connects_with_the_capped_duckdb_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from xomtra_ingest import transform

    base = lake.LakeSettings(
        pg_host="db",
        pg_db="d",
        pg_user="u",
        pg_password="p",
        local_data_path="/data/lake",
        memory_limit="2GB",
    )
    monkeypatch.setattr(transform.LakeSettings, "from_env", staticmethod(lambda *_: base))
    seen: list[lake.LakeSettings] = []
    monkeypatch.setattr(transform, "lake_connection", seen.append)
    monkeypatch.setattr(transform, "build_config", lambda *_: None)
    limit(monkeypatch, 2560)
    transform.config_from_env()
    assert seen[0].memory_limit == "1024MiB"


def test_memory_warnings_never_stop_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any) -> None:
        raise OSError("no /sys")

    monkeypatch.setattr(memory, "swap_limited", broken)
    assert tasks.log_memory_warnings("full") == []

    def worse(*_: Any) -> None:
        raise RuntimeError("anything else")

    monkeypatch.setattr(memory, "swap_limited", worse)
    assert tasks.log_memory_warnings("full") == []


def _shipped_dagster_limit_mib() -> set[int]:
    """The default limit of dagster-daemon in compose.yaml and in .env.example."""
    compose = Path(__file__).resolve().parents[3] / "deploy" / "compose"
    found = re.findall(r"XOMTRA_DAGSTER_MEM_LIMIT:-(\w+)\}", (compose / "compose.yaml").read_text())
    found += re.findall(
        r"^XOMTRA_DAGSTER_MEM_LIMIT=(\w+)$", (compose / ".env.example").read_text(), re.M
    )
    assert found, "no default limit of dagster-daemon found"
    return {memory.parse_size_mib(v) for v in found}  # Docker m = MiB


def test_shipped_dagster_limit_keeps_budget_and_duckdb(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the reserves measured for Gate β (ADR 125 point 7c), the shipped limit of the
    Dagster daemon keeps the compose budget at 2 GiB and the DuckDB limit at 2 GB, and the
    child of the nightly job above the measured 1,441 MiB."""
    monkeypatch.delenv(memory.RESERVE_ENV, raising=False)
    monkeypatch.delenv(memory.JOB_RESERVE_ENV, raising=False)
    (shipped,) = _shipped_dagster_limit_mib()  # compose.yaml and .env.example agree
    full = IngestSettings(edition="full")
    _, choice = tasks.correlation_windows(full, 80, 16384, cgroup_mib=shipped)
    assert choice.budget_mib == 2048
    assert memory.capped_duckdb_limit("2GB", shipped, memory.reserve_mib("full")) == "2GB"
    assert memory.job_rss_limit_mib(shipped, memory.job_reserve_mib()) > 1441


# ---- the DuckDB limit of the nightly analysis (ADR 164) ------------------------------


def _analysis_settings(
    monkeypatch: pytest.MonkeyPatch, edition: str, container: int | None, general: str, own: str
) -> Any:
    base = lake.LakeSettings(
        pg_host="db",
        pg_db="d",
        pg_user="u",
        pg_password="p",
        local_data_path="/data/lake",
        memory_limit=general,
    )
    monkeypatch.setattr(lake.LakeSettings, "from_env", staticmethod(lambda *_: base))
    monkeypatch.setenv("XOMTRA_EDITION", edition)
    monkeypatch.setenv(memory.ANALYSIS_DUCKDB_ENV, own)
    monkeypatch.delenv(memory.JOB_RESERVE_ENV, raising=False)
    limit(monkeypatch, container)
    return tasks.analysis_lake_settings


@pytest.mark.parametrize(
    ("container", "general", "own", "expected"),
    [
        (3584, "2GB", "", "1GiB"),
        (None, "2GB", "", "1GiB"),
        (3008, "2GB", "", "832MiB"),
        (2752, "2GB", "", "576MiB"),
        (2688, "2GB", "", "512MiB"),  # the smallest supported limit
        (3584, "768MB", "", "768MB"),  # a lower general limit still applies
        (3584, "2GB", "600MiB", "600MiB"),
        (3584, "2GB", "300MB", "300MB"),  # never raised to the minimum
        (3584, "2GB", "4GB", "1408MiB"),
        (3584, "2GB", "nonsense", "1GiB"),  # a typo gives the default, not 2 GB
        (None, "2GB", "nonsense", "1GiB"),
        (2752, "2GB", "nonsense", "576MiB"),
    ],
)
def test_analysis_duckdb_limit(
    monkeypatch: pytest.MonkeyPatch, container: int | None, general: str, own: str, expected: str
) -> None:
    settings = _analysis_settings(monkeypatch, "full", container, general, own)
    assert settings().memory_limit == expected


@pytest.mark.parametrize("container", [2687, 2560, 2048, 1984])
def test_analysis_does_not_run_in_a_small_container(
    monkeypatch: pytest.MonkeyPatch, container: int
) -> None:
    settings = _analysis_settings(monkeypatch, "full", container, "2GB", "")
    with pytest.raises(memory.AnalysisMemoryError, match="at least 2688m"):
        settings()


def test_a_lowered_analysis_limit_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(memory, "_reported", set())
    settings = _analysis_settings(monkeypatch, "full", 2752, "2GB", "")
    assert [settings().memory_limit for _ in range(3)] == ["576MiB"] * 3
    lowered = [r for r in caplog.records if "nightly analysis lowered" in r.getMessage()]
    assert len(lowered) == 1


def test_analysis_does_not_run_with_an_unreadable_container_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A limit that is there but makes no sense counts as no memory, not as no limit."""
    broken = tmp_path / "memory.max"
    broken.write_text("garbage\n")
    found = memory.cgroup_limit_mib((str(broken),))
    settings = _analysis_settings(monkeypatch, "full", found, "2GB", "")
    with pytest.raises(memory.AnalysisMemoryError):
        settings()


@pytest.mark.parametrize("container", [None, 2048])
def test_addon_keeps_its_duckdb_limit(
    monkeypatch: pytest.MonkeyPatch, container: int | None
) -> None:
    settings = _analysis_settings(monkeypatch, "lite", container, "512MB", "")
    assert settings().memory_limit == "512MB"


def test_shipped_limits_leave_the_analysis_its_overhead(monkeypatch: pytest.MonkeyPatch) -> None:
    """The condition ADR 125 asked for and no test checked: what DuckDB may use and the
    rest of the process fit the limit the parent stops the process at."""
    (shipped,) = _shipped_dagster_limit_mib()
    compose = (Path(__file__).resolve().parents[3] / "deploy/compose/compose.yaml").read_text()
    (own,) = re.findall(r"XOMTRA_ANALYSIS_DUCKDB_MEMORY_LIMIT:-(\w+)\}", compose)
    assert own == memory.DEFAULT_ANALYSIS_DUCKDB
    settings = _analysis_settings(monkeypatch, "full", shipped, "2GB", own)
    assert settings().memory_limit == own  # the shipped container does not lower it
    process = memory.job_rss_limit_mib(shipped, memory.job_reserve_mib())
    assert process is not None
    assert memory.parse_size_mib(own) + memory.ANALYSIS_OVERHEAD_MIB <= process


def _nightly_steps() -> list[str]:
    """The tasks the nightly analysis calls, read from the job itself: a new step gets
    into the test below without anyone adding it."""
    return re.findall(r"\btasks\.(\w+)\(\s*s\b", inspect.getsource(worker.JOBS["catalog_daily"]))


def test_nightly_steps_are_found() -> None:
    """Every step the job runs is in the test below, whatever arguments it takes."""
    assert _nightly_steps() == [
        "profile_catalog",
        "sync_outside_temperature",
        "find_correlations",
        "find_anomalies",
    ]
    source = inspect.getsource(worker.JOBS["catalog_daily"])
    called = set(re.findall(r"\btasks\.(\w+)\(", source))
    assert called - {"analysis_step", "require_recent_catalog"} == set(_nightly_steps())
    assert len(worker.ANALYSIS_STEPS) == len(_nightly_steps())


@pytest.mark.parametrize("task", _nightly_steps())
def test_every_analysis_step_connects_with_its_limit(
    monkeypatch: pytest.MonkeyPatch, task: str
) -> None:
    _analysis_settings(monkeypatch, "full", 3584, "2GB", "")
    seen: list[str] = []

    class Gate:
        def resetting(self) -> bool:
            return False

    def connect(settings: lake.LakeSettings, **_: Any) -> Any:
        seen.append(settings.memory_limit)
        raise RuntimeError("stop after connect")

    monkeypatch.setattr(tasks, "instance_gate", Gate)
    monkeypatch.setattr(tasks, "_has_silver_entities", lambda: True)
    monkeypatch.setattr(tasks, "_with_ha", lambda *_: (0.0, 0.0))
    monkeypatch.setattr(tasks.analysis_store, "with_overrides", lambda s: s)
    monkeypatch.setattr(tasks.lake, "connect", connect)
    with pytest.raises(RuntimeError, match="stop after connect"):
        getattr(tasks, task)(IngestSettings(edition="full", open_meteo_enabled=True))
    assert seen == ["1GiB"]
    # The other jobs of the same process keep the general limit.
    with pytest.raises(RuntimeError, match="stop after connect"), tasks.open_lake():
        pass
    assert seen == ["1GiB", "2GB"]


@pytest.mark.parametrize(
    ("used", "duckdb_ran_out", "most", "process", "expected"),
    [
        ("1GiB", False, "2GB", 2240, "768MiB"),
        ("768MiB", False, "2GB", 2240, "576MiB"),
        ("600MiB", False, "2GB", 2240, "512MiB"),
        ("512MiB", False, "2GB", 1344, None),
        ("512MB", False, "512MB", 1024, None),  # the add-on: never raised to 512 MiB
        ("300MB", False, "300MB", 2240, None),
        ("1GiB", True, "2GB", 2240, "1408MiB"),  # what the process leaves
        ("832MiB", True, "2GB", 1664, None),
        ("1GiB", True, "2GB", None, "1536MiB"),
        ("600MiB", True, "600MiB", 2240, None),  # the user's own value
        ("512MB", True, "512MB", 1024, None),
    ],
)
def test_retry_duckdb_limit(
    used: str, duckdb_ran_out: bool, most: str, process: int | None, expected: str | None
) -> None:
    got = memory.retry_duckdb_limit(
        used, duckdb_ran_out=duckdb_ran_out, most=most, process_mib=process
    )
    assert got == expected


def test_the_retry_knows_the_users_own_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    def higher(edition: str, general: str, own: str) -> str | None:
        _analysis_settings(monkeypatch, edition, 3584, general, own)
        return tasks.analysis_retry_limit(duckdb_ran_out=True, process_mib=2240)

    assert higher("full", "2GB", "1GiB") == "1408MiB"  # the default compose sets
    assert higher("full", "2GB", "900MiB") is None
    assert higher("full", "768MB", "") is None
    assert higher("lite", "512MB", "") is None


# ---- disk and stored profile (ADR 164 points 6 and 7) ---------------------------------


@pytest.mark.parametrize(
    ("free", "expected"),
    [(40_000, "8GB"), (6000, "3000MiB"), (2048, "1024MiB"), (2047, None), (0, None)],
)
def test_a_step_spills_at_most_half_of_the_free_disk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, free: int, expected: str | None
) -> None:
    settings = _analysis_settings(monkeypatch, "full", 3584, "2GB", "")
    monkeypatch.setattr(tasks.shutil, "disk_usage", lambda _p: SimpleNamespace(free=free * 2**20))
    with tasks.analysis_step("768MiB", str(tmp_path / "run")):
        if expected is None:
            with pytest.raises(memory.AnalysisDiskError, match="2048 MiB"):
                settings()
            return
        got = settings()
    assert got.max_temp_directory_size == expected
    assert (got.memory_limit, got.temp_directory) == ("768MiB", str(tmp_path / "run"))


def test_the_temporary_directory_of_a_run_is_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XOMTRA_DUCKDB_TEMP_DIR", str(tmp_path))
    left, live = tmp_path / "xomtra-analysis-left", tmp_path / "xomtra-analysis-live"
    foreign = tmp_path / "analysis-of-another-tool"
    for d in (left, live, foreign):
        d.mkdir()
        (d / "spill").write_text("x")
    os.utime(left, (1, 1))  # a container stopped long ago
    os.utime(foreign, (1, 1))
    with tasks.analysis_temp_directory() as own:
        assert own is not None
        (Path(own) / "spill").write_text("x")  # a killed child leaves its files
        assert not left.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == [foreign.name, live.name]


def test_only_a_recent_stored_profile_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    con = duckdb.connect()
    con.execute("ATTACH ':memory:' AS lake")

    @contextmanager
    def lake_of_the_test() -> Iterator[duckdb.DuckDBPyConnection]:
        yield con

    monkeypatch.setattr(tasks, "open_lake", lake_of_the_test)
    now = datetime(2026, 6, 3, 4, tzinfo=UTC)
    with pytest.raises(tasks.StoredCatalogError, match="no stored"):
        tasks.require_recent_catalog(now)
    con.execute(
        "INSERT INTO lake.catalog.entity (entity_id, profiled_at) VALUES ('sensor.a', $t)",
        {"t": now - timedelta(hours=48)},
    )
    tasks.require_recent_catalog(now)
    with pytest.raises(tasks.StoredCatalogError, match="too old"):
        tasks.require_recent_catalog(now + timedelta(minutes=1))


def test_an_unusable_temporary_directory_does_not_stop_the_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "file").write_text("x")
    settings = _analysis_settings(monkeypatch, "full", 3584, "2GB", "")
    monkeypatch.setenv("XOMTRA_DUCKDB_TEMP_DIR", str(tmp_path / "file"))
    with tasks.analysis_temp_directory() as own:
        assert own is None
    with tasks.analysis_step(None, str(tmp_path / "file")), pytest.raises(FileExistsError):
        settings()  # in the child, so the run is recorded as failed


def test_both_editions_set_the_temporary_directory() -> None:
    """Without it the check of the free disk has nothing to check (ADR 164 point 7)."""
    root = Path(__file__).resolve().parents[3]
    compose = (root / "deploy/compose/compose.yaml").read_text()
    daemon = compose.split("\n  dagster-daemon:\n")[1].split("\n  dagster-webserver:\n")[0]
    assert "XOMTRA_DUCKDB_TEMP_DIR: /data/" in daemon
    addon = root / "addon/xomtra/rootfs/etc/s6-overlay/s6-rc.d/worker/run"
    assert "XOMTRA_DUCKDB_TEMP_DIR=/data/" in addon.read_text()


@pytest.mark.parametrize(("age", "runs"), [(47, True), (49, False)])
def test_the_night_checks_the_stored_profile_it_uses(
    monkeypatch: pytest.MonkeyPatch, age: int, runs: bool
) -> None:
    con = duckdb.connect()
    con.execute("ATTACH ':memory:' AS lake")
    tasks.catalog.ensure_schema(con)
    con.execute(
        "INSERT INTO lake.catalog.entity (entity_id, profiled_at) VALUES ('sensor.a', $t)",
        {"t": datetime.now(UTC) - timedelta(hours=age)},
    )
    monkeypatch.setattr(tasks, "open_lake", lambda: nullcontext(con))
    ran: list[str] = []
    for name in _nightly_steps():
        monkeypatch.setattr(tasks, name, lambda *_a, _n=name, **_k: ran.append(_n))
    plan = worker.NightPlan(first="outside_temperature", stored_catalog=True)
    with nullcontext() if runs else pytest.raises(tasks.StoredCatalogError, match="too old"):
        worker.JOBS["catalog_daily"](IngestSettings(edition="full"), plan)  # type: ignore[call-arg]
    analyses = ["find_correlations", "find_anomalies"] if runs else []
    assert ran == ["sync_outside_temperature", *analyses]
