"""The nightly analysis of the Dagster job in a child process (ADR 125 point 4): a run
out of memory in the profile is stopped at the limit, recorded with its step and not
retried; the peak of each step goes into the run history."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from hacore import memory
from xomtra_ingest import definitions, isolated, tasks, worker
from xomtra_ingest.settings import IngestSettings

needs_proc = pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="needs /proc")


@pytest.fixture(autouse=True)
def _importable(monkeypatch: pytest.MonkeyPatch) -> None:
    # The child (spawn) imports the jobs below by module name (see test_isolated).
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))


def _steps(_: object) -> str:
    isolated.set_phase("catalog")
    block = bytearray(120 * 1024 * 1024)  # touched: resident
    time.sleep(0.5)
    del block
    isolated.set_phase("correlations")
    time.sleep(0.3)
    return "done"


def _profile_grows(_s: IngestSettings, *_guard: object) -> None:
    # The incident: the profile, before any correlation, grows without bound.
    isolated.set_phase("catalog")
    blocks = []
    for _i in range(40):
        blocks.append(bytearray(20 * 1024 * 1024))
        time.sleep(0.05)
    time.sleep(5)


def _analysis_ok(_s: IngestSettings, *_guard: object) -> dict[str, str]:
    isolated.set_phase("catalog")
    isolated.set_phase("correlations")
    return {"ok": "catalog_daily"}


@needs_proc
def test_peak_of_each_step() -> None:
    out = isolated.run_isolated(_steps, None, poll_seconds=0.05)
    assert out.result == "done"
    assert out.phase_peaks_mib["catalog"] >= 100
    assert out.phase_peaks_mib["correlations"] < out.phase_peaks_mib["catalog"]


def test_job_limit_is_the_container_less_the_reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(memory.JOB_RESERVE_ENV, raising=False)
    monkeypatch.setattr(memory, "cgroup_limit_mib", lambda *_: 3584)
    assert tasks.job_memory_limit_mib() == 2240  # the default less the measured 1344
    monkeypatch.setenv(memory.JOB_RESERVE_ENV, "1GiB")
    assert tasks.job_memory_limit_mib() == 2560
    monkeypatch.setattr(memory, "cgroup_limit_mib", lambda *_: None)
    assert tasks.job_memory_limit_mib() is None  # no container limit: only measured


def _dagster(
    monkeypatch: pytest.MonkeyPatch, job: object, limit: int | None
) -> tuple[bool, worker.MemoryRunStore]:
    store = worker.MemoryRunStore()
    monkeypatch.setattr(definitions, "run_store", lambda: store)
    monkeypatch.setitem(worker.JOBS, "catalog_daily", job)
    monkeypatch.setattr(tasks, "job_memory_limit_mib", lambda: limit)
    monkeypatch.setenv("XOMTRA_TIMEZONE", "Europe/Prague")
    result = definitions.catalog_daily.execute_in_process(raise_on_error=False)
    return result.success, store


@needs_proc
def test_profile_out_of_memory_stops_the_child_not_the_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = time.monotonic()
    ok, store = _dagster(monkeypatch, _profile_grows, 200)
    assert not ok  # the Dagster run fails, the process running it does not
    assert time.monotonic() - started < 15  # stopped at the limit, not run out
    # One run more, with the stored profile. This job never gets past the profile, so the
    # night ends there instead of starting over.
    assert [r.trigger for r in store.runs] == ["dagster", worker.STORED_CATALOG_TRIGGER]
    assert [r.status for r in store.runs] == ["failure", "failure"]
    result = store.results[1]
    assert result["out_of_memory"] is True
    assert result["phase"] == "catalog"
    assert result["phase_peak_rss_mib"]["catalog"] > 150


def test_successful_night_goes_into_the_run_history(monkeypatch: pytest.MonkeyPatch) -> None:
    ok, store = _dagster(monkeypatch, _analysis_ok, None)
    assert ok
    assert store.runs[0].status == "success"
    assert store.results[1]["ok"] == "catalog_daily"
    assert "phase_peak_rss_mib" in store.results[1]
