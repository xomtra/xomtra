"""The nightly analysis in a child process (ADR 078 point 4)."""

import asyncio
import multiprocessing
import os
import pickle
import signal
import time
from pathlib import Path

import pytest

from xomtra_ingest import isolated, worker
from xomtra_ingest.settings import IngestSettings


@pytest.fixture(autouse=True)
def _importable(monkeypatch: pytest.MonkeyPatch) -> None:
    # The child (spawn) imports the jobs below by module name; with
    # --import-mode=importlib that name starts at the repository root.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))


def _ok(n: int) -> dict[str, int]:
    block = bytearray(n * 1024 * 1024)  # n MiB, touched
    return {"size": len(block)}


def _fails(_: object) -> None:
    raise ValueError("boom")


def _memory_error(_: object) -> None:
    raise MemoryError


def _killed(_: object) -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def _grows(_: object) -> None:
    blocks = []
    for _i in range(40):
        blocks.append(bytearray(20 * 1024 * 1024))
        time.sleep(0.05)
    time.sleep(5)


class _NoPickle:
    def __reduce__(self) -> object:
        raise TypeError("cannot pickle this result")


def _unpicklable(_: object) -> _NoPickle:
    return _NoPickle()


def _job_memory(_s: IngestSettings) -> None:
    raise MemoryError


def _job_killed(_s: IngestSettings) -> None:
    time.sleep(0.5)
    os.kill(os.getpid(), signal.SIGKILL)


def _job(_s: IngestSettings) -> dict[str, str]:
    return {"ok": "catalog_daily"}


def _job_fails(_s: IngestSettings) -> dict[str, str]:
    raise ValueError("analysis broke")


def test_result_and_peak_memory() -> None:
    out = isolated.run_isolated(_ok, 64, poll_seconds=0.05)
    assert out.result == {"size": 64 * 1024 * 1024}
    assert out.peak_rss_mib is not None
    assert out.peak_rss_mib >= 64


def test_error_in_the_child() -> None:
    with pytest.raises(isolated.IsolatedJobError, match="ValueError: boom") as err:
        isolated.run_isolated(_fails, None, poll_seconds=0.05)
    assert not err.value.out_of_memory


def test_memory_error_in_the_child() -> None:
    with pytest.raises(isolated.IsolatedJobError, match="MemoryError") as err:
        isolated.run_isolated(_memory_error, None, poll_seconds=0.05)
    assert err.value.out_of_memory


def test_child_killed_like_the_oom_killer() -> None:
    with pytest.raises(isolated.IsolatedJobError, match="exit code -9") as err:
        isolated.run_isolated(_killed, None, poll_seconds=0.05)
    assert err.value.out_of_memory


def test_unpicklable_result_names_the_cause() -> None:
    with pytest.raises(isolated.IsolatedJobError, match="cannot pickle") as err:
        isolated.run_isolated(_unpicklable, None, poll_seconds=0.05)
    assert not err.value.out_of_memory


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="needs /proc")
def test_limit_stops_the_child() -> None:
    started = time.monotonic()
    with pytest.raises(isolated.IsolatedJobError, match="memory limit of 200 MiB") as err:
        isolated.run_isolated(_grows, None, rss_limit_mib=200, poll_seconds=0.05)
    assert err.value.out_of_memory
    assert err.value.peak_rss_mib is not None
    assert err.value.peak_rss_mib > 200
    assert time.monotonic() - started < 5  # stopped, not run to the end


def _scheduler(job: object) -> worker.Scheduler:
    return worker.Scheduler(
        IngestSettings(timezone="Europe/Prague"),
        worker.MemoryRunStore(),
        jobs={"catalog_daily": job},  # type: ignore[dict-item]
        isolated_jobs={"catalog_daily"},
    )


def test_scheduler_records_peak_memory() -> None:
    sched = _scheduler(_job)
    assert sched.run_job("catalog_daily", "schedule")
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    result = store.results[1]
    assert result["ok"] == "catalog_daily"
    assert isinstance(result["peak_rss_mib"], int)


def test_scheduler_failure_in_the_child_is_a_failed_run() -> None:
    sched = _scheduler(_job_fails)
    assert not sched.run_job("catalog_daily", "schedule")
    run = sched.store.recent()[0]
    assert run.status == "failure"
    assert run.error is not None
    assert "analysis broke" in run.error
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    assert store.results[1]["out_of_memory"] is False


def test_registered_isolated_jobs_pickle_for_the_child() -> None:
    # spawn pickles the job by reference: a lambda or closure would fail every night
    for job in worker.ISOLATED_JOBS:
        fn = worker.JOBS[job]
        assert pickle.loads(pickle.dumps(fn)) is fn  # noqa: S301 - our own object
    env_job = worker._with_env_settings
    assert pickle.loads(pickle.dumps(env_job)) is env_job  # noqa: S301 - our own object


def test_settings_do_not_cross_the_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[object, ...]] = []

    def fake(fn: object, *args: object) -> isolated.IsolatedResult:
        sent.append((fn, *args))
        return isolated.IsolatedResult({"ok": 1}, 10.0)

    monkeypatch.setattr(isolated, "run_isolated", fake)
    sched = _scheduler(_job)
    assert sched.run_job("catalog_daily")
    assert sent == [(worker._with_env_settings, _job)]


def test_watch_failure_stops_the_child(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: object) -> None:
        raise OSError("poll failed")

    monkeypatch.setattr(isolated, "_watch", broken)
    with pytest.raises(OSError, match="poll failed"):
        isolated.run_isolated(_grows, None)
    # the child was killed and reaped: no child of this process is left
    assert multiprocessing.active_children() == []


def test_only_the_analysis_is_isolated_by_default() -> None:
    assert {"catalog_daily"} == worker.ISOLATED_JOBS
    default = worker.Scheduler(IngestSettings(timezone="Europe/Prague"), worker.MemoryRunStore())
    assert default.isolated_jobs == worker.ISOLATED_JOBS
    own = worker.Scheduler(
        IngestSettings(timezone="Europe/Prague"),
        worker.MemoryRunStore(),
        jobs={"catalog_daily": _job},
    )
    assert own.isolated_jobs == frozenset()


@pytest.mark.parametrize("job", [_job_memory, _job_killed])
def test_scheduler_out_of_memory_is_a_failed_run(job: object) -> None:
    sched = _scheduler(job)
    assert not sched.run_job("catalog_daily", "schedule")
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    assert store.runs[0].status == "failure"
    assert store.results[1]["out_of_memory"] is True


async def test_event_loop_keeps_running_while_the_child_dies() -> None:
    # The stream runs in the event loop of the worker; the job in a thread (run()).
    sched = _scheduler(_job_killed)
    ticks = 0

    async def stream() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.05)

    task = asyncio.create_task(stream())
    ok = await asyncio.to_thread(sched.run_job, "catalog_daily", "schedule")
    await asyncio.sleep(0.2)
    after = ticks
    await asyncio.sleep(0.2)
    task.cancel()
    assert not ok
    assert ticks > after > 5  # ticked during the run and still ticks after it
