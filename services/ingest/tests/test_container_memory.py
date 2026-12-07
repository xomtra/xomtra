"""The job processes take the limit of their container into account (ADR 125 point 3):
the budget of the analysis, the limit of the worker's analysis process and the DuckDB
limit that ``open_lake`` connects with."""

from __future__ import annotations

from typing import Any

import pytest

from hacore import lake, memory
from xomtra_ingest import tasks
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
    assert choice.budget_mib == 1664  # 3 GB less the measured reserve of 1408


def test_worker_analysis_limit_takes_the_container_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks.analysis_window, "mem_total_mib", lambda *_: 16384)
    limit(monkeypatch, None)
    lite = IngestSettings(edition="lite")
    assert tasks.analysis_memory_limit_mib(lite, stored=False) == 1024
    limit(monkeypatch, 1216)
    assert tasks.analysis_memory_limit_mib(lite, stored=False) == 512  # less 704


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
    limit(monkeypatch, 2432)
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
    limit(monkeypatch, 2432)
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
