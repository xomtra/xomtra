"""The job processes take the limit of their container into account (ADR 125 point 3):
the budget of the analysis, the limit of the worker's analysis process and the DuckDB
limit that ``open_lake`` connects with."""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from typing import Any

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
    return re.findall(r"\btasks\.(\w+)\(", inspect.getsource(worker.JOBS["catalog_daily"]))


def test_nightly_steps_are_found() -> None:
    assert {"profile_catalog", "sync_outside_temperature"} <= set(_nightly_steps())
    assert {"find_correlations", "find_anomalies"} <= set(_nightly_steps())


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
