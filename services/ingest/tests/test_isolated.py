"""The nightly analysis in a child process (ADR 078 point 4)."""

import asyncio
import multiprocessing
import os
import pickle
import signal
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from hacore import analysis_window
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


def _job_memory(_s: IngestSettings, *_guard: object) -> None:
    raise MemoryError


def _job_killed(_s: IngestSettings, *_guard: object) -> None:
    time.sleep(0.5)
    os.kill(os.getpid(), signal.SIGKILL)


def _job(_s: IngestSettings, *_guard: object) -> dict[str, str]:
    return {"ok": "catalog_daily"}


def _job_fails(_s: IngestSettings, *_guard: object) -> dict[str, str]:
    raise ValueError("analysis broke")


def _echo(value: object) -> object:
    return value


def _phase_then_killed(_: object) -> None:
    isolated.set_phase("anomalies")
    os.kill(os.getpid(), signal.SIGKILL)


def _job_phase_memory(phase: str) -> Callable[..., None]:
    return {"correlations": _job_correlations_memory, "catalog": _job_catalog_memory}[phase]


def _job_correlations_memory(_s: IngestSettings, *_guard: object) -> None:
    isolated.set_phase("correlations")
    raise MemoryError


def _job_catalog_memory(_s: IngestSettings, *_guard: object) -> None:
    isolated.set_phase("catalog")
    raise MemoryError


def _job_grows_in_correlations(_s: IngestSettings, *_guard: object) -> None:
    isolated.set_phase("correlations")
    _grows(None)


def _job_anomalies_memory(_s: IngestSettings, *_guard: object) -> None:
    isolated.set_phase("anomalies")
    raise MemoryError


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

    def fake(fn: object, *args: object, **_kw: object) -> isolated.IsolatedResult:
        sent.append((fn, *args))
        return isolated.IsolatedResult({"ok": 1}, 10.0)

    monkeypatch.setattr(isolated, "run_isolated", fake)
    sched = _scheduler(_job)
    assert sched.run_job("catalog_daily")
    assert sent == [(worker._with_env_settings, _job, (), 0, False)]


def test_watch_failure_stops_the_child(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: object, **_kw: object) -> None:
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
    # retried once, one step shorter (ADR 078 point 4), and no more
    assert [r.trigger for r in store.runs] == ["schedule", "retry-out-of-memory"]
    assert store.runs[1].status == "failure"
    assert store.results[2]["out_of_memory"] is True


def test_failure_that_is_not_memory_is_not_retried() -> None:
    sched = _scheduler(_job_fails)
    assert not sched.run_job("catalog_daily", "schedule")
    assert len(sched.store.recent()) == 1


def test_the_retry_gets_the_history_and_one_step_down(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[object, ...]] = []

    def fake(fn: object, *args: object, **_kw: object) -> isolated.IsolatedResult:
        sent.append(args)
        if len(sent) == 1:
            raise isolated.IsolatedJobError("oom", peak_rss_mib=990.0, out_of_memory=True)
        return isolated.IsolatedResult({"correlations": [{"window": _window(60)}]}, 500.0)

    monkeypatch.setattr(isolated, "run_isolated", fake)
    sched = _scheduler(_job)
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    store.finish(store.start("catalog_daily", "schedule"), "success", None, _night(90, 700))
    assert sched.run_job("catalog_daily", "schedule")
    history = (analysis_window.PastRun(90, "auto", 1024, 700),)
    assert sent == [(_job, history, 0, False), (_job, history, 1, True)]
    assert store.results[3]["peak_rss_mib"] == 500


def _window(days: int, mode: str = "auto", budget: int = 1024) -> dict[str, object]:
    return {"window_days": days, "mode": mode, "budget_mib": budget}


def _night(days: int, peak: int | None) -> dict[str, object]:
    return {
        "correlations": [{"window": _window(days)}, {"window": _window(days)}],
        "peak_rss_mib": peak,
    }


def test_past_runs_reads_the_results_and_stops_at_old_records() -> None:
    old = {"correlations": [{"window_days": 365}]}  # before ADR 078: no window
    runs = worker.past_runs([_night(120, 400), _night(180, None), old, _night(365, 300)])
    assert runs == (
        analysis_window.PastRun(120, "auto", 1024, 400),
        analysis_window.PastRun(180, "auto", 1024, None),
    )
    assert worker.past_runs([None, _night(30, 1)]) == ()


def test_store_outcomes_newest_first() -> None:
    store = worker.MemoryRunStore()
    for n, status in enumerate(["success", "failure", "success"]):
        run = store.start("catalog_daily", "schedule")
        store.finish(run, status, None, {"n": n})
    store.finish(store.start("ingest_hourly", "schedule"), "success", None, {"n": 9})
    store.start("catalog_daily", "manual")  # still running: not an outcome
    assert store.outcomes("catalog_daily", 5) == [
        ("schedule", "success", {"n": 2}),
        ("schedule", "failure", {"n": 1}),
        ("schedule", "success", {"n": 0}),
    ]
    assert len(store.outcomes("catalog_daily", 1)) == 1


def test_failed_nights_count_retries_out_of_memory_since_the_last_success() -> None:
    oom = {"out_of_memory": True}
    night = [("retry-out-of-memory", "failure", oom), ("schedule", "failure", oom)]
    ok = ("schedule", "success", _night(90, 500))
    assert worker.failed_nights([]) == 0
    assert worker.failed_nights([*night, *night, ok, *night]) == 2
    # a failure that is not memory, or a first run that failed alone, does not count
    other = ("retry-out-of-memory", "failure", {"out_of_memory": False})
    assert worker.failed_nights([other, ("schedule", "failure", oom), ok]) == 0


def test_a_night_after_two_out_of_memory_runs_starts_below_the_failed_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[object, ...]] = []

    def fake(fn: object, *args: object, **_kw: object) -> isolated.IsolatedResult:
        sent.append(args)
        if len(sent) <= 2:
            raise isolated.IsolatedJobError("oom", peak_rss_mib=990.0, out_of_memory=True)
        return isolated.IsolatedResult({"correlations": [{"window": _window(60)}]}, 500.0)

    monkeypatch.setattr(isolated, "run_isolated", fake)
    sched = _scheduler(_job)
    assert not sched.run_job("catalog_daily", "schedule")  # both runs out of memory
    assert sched.run_job("catalog_daily", "schedule")  # the next night
    # night 1: start, retry one step shorter; night 2 starts below that retry
    assert [a[2] for a in sent] == [0, 1, 2]


def test_unreadable_past_runs_fall_back_to_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[object, ...]] = []

    def fake(fn: object, *args: object, **_kw: object) -> isolated.IsolatedResult:
        sent.append(args)
        return isolated.IsolatedResult({"ok": 1}, 10.0)

    def broken(*_a: object) -> None:
        raise OSError("database gone")

    monkeypatch.setattr(isolated, "run_isolated", fake)
    sched = _scheduler(_job)
    monkeypatch.setattr(sched.store, "outcomes", broken)
    assert sched.run_job("catalog_daily", "schedule")
    assert sent == [(_job, (), 0, False)]


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="needs /proc")
def test_peak_is_the_childs_own_not_the_workers() -> None:
    # ru_maxrss keeps the parent's peak across fork and exec; VmHWM does not
    big = b"x" * (300 << 20)  # the worker grows by 300 MiB (written, so resident)
    out = isolated.run_isolated(_echo, 1, poll_seconds=0.05)
    assert out.peak_rss_mib is not None
    assert out.peak_rss_mib < len(big) >> 20


def test_history_crosses_a_real_child() -> None:
    history = (
        analysis_window.PastRun(90, "auto", 1024, 700),
        analysis_window.PastRun(120, "auto", 1024, None, after_oom=True),
    )
    assert isolated.run_isolated(_echo, history, poll_seconds=0.05).result == history


def test_the_phase_survives_a_kill() -> None:
    with pytest.raises(isolated.IsolatedJobError) as err:
        isolated.run_isolated(_phase_then_killed, None, poll_seconds=0.05)
    assert err.value.out_of_memory
    assert err.value.phase == "anomalies"


def test_set_phase_outside_a_child_does_nothing() -> None:
    isolated.set_phase("correlations")  # the worker itself: no shared buffer
    assert isolated._phase is None


def test_out_of_memory_in_the_anomalies_is_not_retried() -> None:
    sched = _scheduler(_job_anomalies_memory)
    assert not sched.run_job("catalog_daily", "schedule")
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    assert [r.trigger for r in store.runs] == ["schedule"]
    assert store.results[1]["out_of_memory"] is True
    assert store.results[1]["phase"] == "anomalies"


@pytest.mark.parametrize(
    ("phase", "triggers"),
    [
        ("correlations", ["schedule", "retry-out-of-memory"]),
        ("catalog", ["schedule"]),
    ],
)
def test_only_the_correlations_are_retried(phase: str, triggers: list[str]) -> None:
    sched = _scheduler(_job_phase_memory(phase))
    assert not sched.run_job("catalog_daily", "schedule")
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    assert [r.trigger for r in store.runs] == triggers
    assert store.results[1]["phase"] == phase


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="needs /proc")
def test_the_budget_stops_a_real_child_and_the_retry_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker.tasks.analysis_store, "load_overrides", lambda _s: {})
    sched = worker.Scheduler(
        IngestSettings(timezone="Europe/Prague", analysis_memory_budget="200MiB"),
        worker.MemoryRunStore(),
        jobs={"catalog_daily": _job_grows_in_correlations},
        isolated_jobs={"catalog_daily"},
    )
    started = time.monotonic()
    assert not sched.run_job("catalog_daily", "schedule")
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    assert [r.trigger for r in store.runs] == ["schedule", "retry-out-of-memory"]
    for run in (1, 2):
        assert store.results[run]["out_of_memory"] is True
        assert store.results[run]["phase"] == "correlations"
        assert store.results[run]["peak_rss_mib"] > 200
    assert "memory limit of 200 MiB" in str(store.runs[0].error)
    assert time.monotonic() - started < 10  # stopped, not run to the end


def test_the_child_gets_the_budget_as_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    limits: list[object] = []

    def fake(fn: object, *args: object, **kw: object) -> isolated.IsolatedResult:
        limits.append(kw.get("rss_limit_mib"))
        return isolated.IsolatedResult({"ok": 1}, 10.0)

    monkeypatch.setattr(isolated, "run_isolated", fake)
    monkeypatch.setattr(worker.tasks.analysis_store, "load_overrides", lambda _s: {})
    sched = worker.Scheduler(
        IngestSettings(timezone="Europe/Prague", analysis_memory_budget="700MiB"),
        worker.MemoryRunStore(),
        jobs={"catalog_daily": _job},
        isolated_jobs={"catalog_daily"},
    )
    assert sched.run_job("catalog_daily")
    assert limits == [700]
    # a fixed window runs as it is, even above the budget: no limit
    monkeypatch.setattr(
        worker.tasks.analysis_store, "load_overrides", lambda _s: {"analysis_window": "365"}
    )
    assert sched.run_job("catalog_daily")
    assert limits == [700, None]


def test_unreadable_stored_budget_keeps_the_environment_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_s: object) -> None:
        raise RuntimeError("store broken")

    monkeypatch.setattr(worker.tasks.analysis_store, "with_overrides", broken)
    sched = worker.Scheduler(
        IngestSettings(
            timezone="Europe/Prague", analysis_memory_budget="600MiB", analysis_window="365"
        ),
        worker.MemoryRunStore(),
    )
    # the stored window is unknown: the budget applies even to a fixed window here
    assert sched._memory_limit_mib() == 600

    # neither readable: the default budget of the edition, never no limit
    def no_ram() -> None:
        raise RuntimeError("meminfo broken")

    monkeypatch.setattr(worker.tasks.analysis_window, "mem_total_mib", no_ram)
    edition = sched.settings.edition.value
    assert sched._memory_limit_mib() == analysis_window.DEFAULT_BUDGET_MIB[edition]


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
