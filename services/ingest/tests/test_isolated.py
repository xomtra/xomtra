"""The nightly analysis in a child process (ADR 078 point 4)."""

import asyncio
import multiprocessing
import os
import pickle
import signal
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import duckdb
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


def _two_steps() -> None:
    isolated.set_phase("catalog")
    isolated.report_step("catalog", {"entities": 3})
    isolated.report_step("outside_temperature", {})
    isolated.set_phase("correlations")


def _steps_then_duckdb_memory(_: object) -> None:
    _two_steps()
    _sort_in_duckdb("8GB", "list(repeat(x::VARCHAR, 100))")


def _steps_then_duckdb_disk(_: object) -> None:
    _two_steps()
    _sort_in_duckdb("0KB", "count(DISTINCT x)")


def _sort_in_duckdb(disk: str, what: str) -> None:
    with tempfile.TemporaryDirectory() as temp:
        config = {"memory_limit": "60MB", "max_temp_directory_size": disk, "temp_directory": temp}
        duckdb.connect(config=config).execute(f"SELECT {what} FROM range(20000000) t(x)")


def _steps_then_killed(_: object) -> None:
    _two_steps()
    os.kill(os.getpid(), signal.SIGKILL)


def _job_grows_in_correlations(_s: IngestSettings, *_guard: object) -> None:
    isolated.set_phase("correlations")
    _grows(None)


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
    assert sent == [(worker._with_env_settings, _job, worker.NightPlan())]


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


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """DuckDB limits as in compose: 1 GiB in the analysis, 2 GB elsewhere."""
    monkeypatch.setattr(worker.tasks, "job_lake_settings", lambda: None)
    monkeypatch.setattr(worker.tasks, "_analysis_duckdb_limits", lambda _s: ("1GiB", "2GB"))
    monkeypatch.delenv("XOMTRA_DUCKDB_TEMP_DIR", raising=False)


def _runs(sched: worker.Scheduler) -> tuple[list[str], list[str]]:
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    return [r.trigger for r in store.runs], [r.status for r in store.runs]


@pytest.mark.usefixtures("limits")
@pytest.mark.parametrize("job", [_job_memory, _job_killed])
def test_scheduler_out_of_memory_is_a_failed_run(job: object) -> None:
    sched = _scheduler(job)
    assert not sched.run_job("catalog_daily", "schedule")
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    assert store.results[1]["out_of_memory"] is True
    # The job names no step, so each run dies in its first one: every step is retried at
    # most once, and only the profile has a replacement.
    assert _runs(sched) == (
        ["schedule", "retry-out-of-memory", "stored-catalog", "retry-out-of-memory"],
        ["failure"] * 4,
    )


def test_failure_that_is_not_memory_is_not_retried() -> None:
    sched = _scheduler(_job_fails)
    assert not sched.run_job("catalog_daily", "schedule")
    assert len(sched.store.recent()) == 1


class Nights:
    """``run_isolated`` that plays given ends of the runs and keeps their plans."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *ends: object) -> None:
        self.ends = list(ends)
        self.plans: list[worker.NightPlan] = []
        monkeypatch.setattr(isolated, "run_isolated", self)

    def __call__(self, _fn: object, _job: object, plan: worker.NightPlan, **_kw: object) -> object:
        self.plans.append(plan)
        end = self.ends.pop(0)
        if isinstance(end, Exception):
            raise end
        return end


def _oom(phase: str | None, *done: str, duckdb: bool = False) -> isolated.IsolatedJobError:
    peaks = dict.fromkeys(done, 700) | ({phase: 2300} if phase else {})
    return isolated.IsolatedJobError(
        "oom",
        peak_rss_mib=2300.0,
        out_of_memory=True,
        phase=phase,
        phase_peaks_mib=peaks,
        duckdb_memory=duckdb,
        steps={step: f"{step} of run 1" for step in done},
    )


@pytest.mark.usefixtures("limits")
@pytest.mark.parametrize(("duckdb", "limit"), [(False, "768MiB"), (True, "1408MiB")])
@pytest.mark.parametrize("step", worker.ANALYSIS_STEPS)
def test_each_step_is_repeated_once_with_another_duckdb_limit(
    monkeypatch: pytest.MonkeyPatch, step: str, duckdb: bool, limit: str
) -> None:
    n = worker.ANALYSIS_STEPS.index(step)
    before, rest = worker.ANALYSIS_STEPS[:n], worker.ANALYSIS_STEPS[n:]
    nights = Nights(
        monkeypatch,
        _oom(step, *before, duckdb=duckdb),
        isolated.IsolatedResult(
            {s: f"{s} of run 2" for s in rest}, 900.0, dict.fromkeys(rest, 900)
        ),
    )
    sched = _scheduler(_job)
    sched._memory_limit = lambda: 2240
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    store.finish(store.start("catalog_daily", "schedule"), "success", None, _night(90, 700))
    assert sched.run_job("catalog_daily", "schedule")
    first, retry = nights.plans
    assert first == worker.NightPlan(history=(analysis_window.PastRun(90, "auto", 1024, 700),))
    # the same window and history, only the failed step gets the other limit
    assert retry == replace(first, first=step, duckdb_limits=((step, limit),))
    # one record of the whole night, without the peak of the run that was stopped
    result = store.results[3]
    assert {s: result[s] for s in worker.ANALYSIS_STEPS} == {
        **{s: f"{s} of run 1" for s in before},
        **{s: f"{s} of run 2" for s in rest},
    }
    assert result["peak_rss_mib"] == 900
    assert result["phase_peak_rss_mib"] == dict.fromkeys(before, 700) | dict.fromkeys(rest, 900)


@pytest.mark.usefixtures("limits")
def test_two_steps_may_each_be_repeated_once(monkeypatch: pytest.MonkeyPatch) -> None:
    nights = Nights(monkeypatch, _oom("correlations"), _oom("anomalies"), _oom("anomalies"))
    sched = _scheduler(_job)
    assert not sched.run_job("catalog_daily", "schedule")
    assert _runs(sched)[0] == ["schedule", "retry-out-of-memory", "retry-out-of-memory"]
    assert nights.plans[2].first == "anomalies"
    assert nights.plans[2].duckdb_limits == (("correlations", "768MiB"), ("anomalies", "768MiB"))


@pytest.mark.usefixtures("limits")
def test_a_failed_profile_leaves_the_stored_one_and_a_failed_night(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ok = isolated.IsolatedResult({"correlations": [], "anomalies": {}}, 800.0)
    nights = Nights(monkeypatch, _oom("catalog"), _oom("catalog"), ok)
    sched = _scheduler(_job)
    assert not sched.run_job("catalog_daily", "schedule")
    assert _runs(sched) == (
        ["schedule", "retry-out-of-memory", "stored-catalog"],
        ["failure"] * 3,
    )
    last = nights.plans[2]
    assert (last.first, last.stored_catalog) == ("outside_temperature", True)
    store = sched.store
    assert isinstance(store, worker.MemoryRunStore)
    assert store.runs[2].error == worker.STORED_CATALOG_ERROR
    assert store.results[3]["correlations"] == []


@pytest.mark.usefixtures("limits")
def test_no_retry_when_no_other_limit_can_help(monkeypatch: pytest.MonkeyPatch) -> None:
    # the add-on: 512 MB is the minimum already, and nothing goes above the user's value
    monkeypatch.setattr(worker.tasks, "_analysis_duckdb_limits", lambda _s: ("512MB", "512MB"))
    for ran_out in (False, True):
        nights = Nights(monkeypatch, _oom("correlations", duckdb=ran_out))
        sched = _scheduler(_job)
        assert not sched.run_job("catalog_daily", "schedule")
        assert len(nights.plans) == 1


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


def test_failed_nights_count_correlations_out_of_memory_since_the_last_success() -> None:
    oom = {"out_of_memory": True, "phase": "correlations"}
    night = [("retry-out-of-memory", "failure", oom), ("schedule", "failure", oom)]
    alone = ("schedule", "failure", oom)  # no other limit could help: no retry
    ok = ("schedule", "success", _night(90, 500))
    assert worker.failed_nights([]) == 0
    assert worker.failed_nights([*night, alone, *night, ok, *night]) == 3
    # a retry that ended otherwise, or another step, is not helped by a shorter window
    other = ("retry-out-of-memory", "failure", {"out_of_memory": False})
    assert worker.failed_nights([other, alone, ok]) == 0
    anomalies = ("schedule", "failure", {"out_of_memory": True, "phase": "anomalies"})
    assert worker.failed_nights([anomalies, ok]) == 0


@pytest.mark.usefixtures("limits")
def test_the_night_after_a_failed_retry_starts_one_step_shorter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ok = isolated.IsolatedResult({"correlations": [{"window": _window(60)}]}, 500.0)
    nights = Nights(monkeypatch, _oom("correlations"), _oom("correlations"), ok)
    sched = _scheduler(_job)
    assert not sched.run_job("catalog_daily", "schedule")
    assert sched.run_job("catalog_daily", "schedule")  # the next night
    assert [p.step_down for p in nights.plans] == [0, 0, 1]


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
    assert sent == [(_job, worker.NightPlan())]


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


def test_a_real_child_hands_over_its_steps_and_the_kind_of_memory() -> None:
    for job, duckdb_memory, out_of_memory in (
        (_steps_then_duckdb_memory, True, True),
        (_steps_then_duckdb_disk, False, False),
        (_steps_then_killed, False, True),
    ):
        with pytest.raises(isolated.IsolatedJobError) as err:
            isolated.run_isolated(job, None, poll_seconds=0.05)
        assert (err.value.duckdb_memory, err.value.out_of_memory) == (duckdb_memory, out_of_memory)
        # the full disk, not any other error of the query
        assert ("max_temp_directory_size" in str(err.value)) == (job is _steps_then_duckdb_disk)
        assert err.value.steps == {"catalog": {"entities": 3}, "outside_temperature": {}}
        assert err.value.phase == "correlations"


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="needs /proc")
@pytest.mark.usefixtures("limits")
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
