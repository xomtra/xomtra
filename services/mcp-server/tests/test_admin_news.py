"""The news job of the admin GUI (ADR 075 §8 to §10): schedule, toggles, audit."""

from __future__ import annotations

import asyncio
import itertools
import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr

from hacore.news.feed import Trust
from hacore.news.schedule import State, after_attempt
from hacore.news.store import Switches
from xomtra_mcp.admin import news as job_mod
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.news import NewsJob, build_job, news_edition
from xomtra_mcp.audit import AuditRecord

START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


class MemoryStore:
    def __init__(self, *, fail_loads: int = 0) -> None:
        self.state: State | None = None
        self.fail_loads = fail_loads

    def load(self, initial: State) -> tuple[State, Trust]:
        if self.fail_loads:
            self.fail_loads -= 1
            raise RuntimeError("database down")
        self.state = self.state or initial
        return self.state, Trust()

    def save_attempt(
        self, state: State, now: datetime, result: str, feed: Any = None, **_: Any
    ) -> None:
        self.state = state


class Stop(BaseException):
    pass


def run_until(
    job: NewsJob, attempts: list[dict[str, Any]], count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs the job with a fake attempt until ``count`` attempts were made."""

    def fake_attempt(
        store: MemoryStore, initial: State, now: datetime, **kw: Any
    ) -> tuple[State, str]:
        attempts.append({"now": now, **kw})
        state, _ = store.load(initial)
        new = after_attempt(state, now, ok=True, responded=True, marked=False)
        store.save_attempt(new, now, "ok")
        if len(attempts) >= count:
            raise Stop
        return new, "ok seq=1 key=k1"

    monkeypatch.setattr(job_mod.news, "attempt", fake_attempt)
    with pytest.raises(Stop):
        asyncio.run(job.run())


def make_job(store: MemoryStore, clock: Clock, audit: list[tuple[str, dict[str, Any]]]) -> NewsJob:
    async def write(tool: str, arguments: dict[str, Any]) -> None:
        audit.append((tool, arguments))

    return NewsJob(
        store,
        write,
        version="0.13.0",
        edition="addon",
        count_enabled=False,
        clock=clock,
        rng=random.Random(3),  # noqa: S311 - reproducible schedule
        sleep=clock.sleep,
        switches=Switches,  # news on, count off (never chosen, ADR 134 point 7A)
    )


def test_edition_in_the_request() -> None:
    assert news_edition("lite") == "addon"
    assert news_edition("full") == "compose"
    assert news_edition(" LITE ") == "addon"
    assert news_edition("anything") == "compose"


def test_configuration_false_means_no_job() -> None:
    async def write(tool: str, arguments: dict[str, Any]) -> None:
        raise AssertionError("not called")

    common: dict[str, Any] = {"version": "0.13.0", "xomtra_edition": "lite"}
    assert build_job("dsn", write, enabled=False, count_enabled=True, **common) is None
    assert build_job(None, write, enabled=True, count_enabled=True, **common) is None
    job = build_job("host=x", write, enabled=True, count_enabled=False, **common)
    assert job is not None
    assert (job.edition, job.count_enabled) == ("addon", False)


def test_first_attempt_waits_for_first_due_then_daily(monkeypatch: pytest.MonkeyPatch) -> None:
    clock, store = Clock(START), MemoryStore()
    audit: list[tuple[str, dict[str, Any]]] = []
    job = make_job(store, clock, audit)
    attempts: list[dict[str, Any]] = []
    run_until(job, attempts, 3, monkeypatch)
    assert store.state is not None
    first_due = store.state.first_due  # stored once, kept by every later attempt
    assert timedelta(hours=1) <= attempts[0]["now"] - START <= timedelta(hours=24)
    assert attempts[0]["now"] >= first_due
    days = [a["now"].date() for a in attempts]
    assert len(set(days)) == 3  # one a day
    assert all(a["count_enabled"] is False for a in attempts)  # XOMTRA_NEWS_COUNT=false
    assert all(a["edition"] == "addon" and a["version"] == "0.13.0" for a in attempts)
    assert max(clock.slept) <= job_mod.MAX_SLEEP.total_seconds()
    assert audit[0] == ("news_config", {"news": True, "news_count": False, "edition": "addon"})


def test_every_attempt_is_audited_without_content(monkeypatch: pytest.MonkeyPatch) -> None:
    clock, store = Clock(START), MemoryStore()
    audit: list[tuple[str, dict[str, Any]]] = []
    job = make_job(store, clock, audit)

    def fake_attempt(*a: Any, **kw: Any) -> tuple[State, str]:
        return State(first_due=START), "refused: " + "x" * 200

    monkeypatch.setattr(job_mod.news, "attempt", fake_attempt)
    _, result = asyncio.run(job.check(State(first_due=START)))
    assert result.startswith("refused:")
    assert audit == [
        ("news_attempt", {"edition": "addon", "count_enabled": False}),
        ("news_check", {"result": ("refused: " + "x" * 200)[:80], "edition": "addon"}),
    ]


def test_audit_down_means_no_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    clock, store = Clock(START), MemoryStore()
    job = make_job(store, clock, [])

    async def down(tool: str, arguments: dict[str, Any]) -> None:
        if tool == "news_attempt":
            raise RuntimeError("audit down")

    job.audit = down

    def never(*a: Any, **kw: Any) -> tuple[State, str]:
        raise AssertionError("attempted without an audit record")

    monkeypatch.setattr(job_mod.news, "attempt", never)
    with pytest.raises(RuntimeError):
        asyncio.run(job.check(State(first_due=START)))


def test_database_down_pauses_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    clock, store = Clock(START), MemoryStore(fail_loads=2)
    job = make_job(store, clock, [])
    attempts: list[dict[str, Any]] = []
    run_until(job, attempts, 1, monkeypatch)
    pauses = [s for s in clock.slept if s == job_mod.ERROR_PAUSE.total_seconds()]
    assert len(pauses) == 2
    assert len(attempts) == 1


def test_audit_down_at_start_retries_before_any_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    clock, store = Clock(START), MemoryStore()
    calls: list[str] = []

    async def write(tool: str, arguments: dict[str, Any]) -> None:
        calls.append(tool)
        if len(calls) == 1:
            raise RuntimeError("audit down")

    job = make_job(store, clock, [])
    job.audit = write
    attempts: list[dict[str, Any]] = []
    run_until(job, attempts, 1, monkeypatch)
    # The attempt stops the run, so both records were written before it.
    assert calls == ["news_config", "news_config", "news_attempt"]
    assert len(attempts) == 1


class MemoryAudit:
    def __init__(self) -> None:
        self.records: list[AuditRecord] = []

    async def write(self, record: AuditRecord) -> None:
        self.records.append(record)


def admin_settings(**kw: Any) -> AdminSettings:
    values: dict[str, Any] = {
        "auth_mode": "none",
        "audit_pg_host": "db",
        "audit_admin_password": SecretStr("p"),
    }
    values.update(kw)
    return AdminSettings(**values)


def test_news_false_in_the_configuration_is_recorded_and_starts_nothing() -> None:
    audit = MemoryAudit()
    app = AdminApp(admin_settings(news=False), data=None, audit=audit)
    assert asyncio.run(app.start_news()) is None
    (record,) = audit.records
    assert record.tool == "admin:news_config"
    assert record.arguments == {"news": False, "news_count": True}


def test_settings_read_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XOMTRA_NEWS", "False")  # as the add-on's options print it
    monkeypatch.setenv("XOMTRA_NEWS_COUNT", "false")
    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    s = admin_settings()
    assert (s.news, s.news_count, s.edition) == (False, False, "lite")
    job = asyncio.run(
        AdminApp(admin_settings(news=True), data=None, audit=MemoryAudit()).start_news()
    )
    assert job is not None
    assert (job.edition, job.count_enabled) == ("addon", False)


def test_audit_down_after_an_attempt_pauses_and_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    clock, store = Clock(START), MemoryStore()
    calls: list[str] = []

    async def write(tool: str, arguments: dict[str, Any]) -> None:
        calls.append(tool)
        if tool == "news_check" and calls.count("news_check") == 1:
            raise RuntimeError("audit down")

    job = make_job(store, clock, [])
    job.audit = write
    attempts: list[dict[str, Any]] = []
    run_until(job, attempts, 2, monkeypatch)
    assert job_mod.ERROR_PAUSE.total_seconds() in clock.slept
    # The failed audit happened after the attempt was stored: no second attempt that day.
    assert attempts[0]["now"].date() != attempts[1]["now"].date()


def test_missing_settings_mean_the_documented_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("XOMTRA_NEWS", "XOMTRA_NEWS_COUNT", "XOMTRA_EDITION"):
        monkeypatch.delenv(name, raising=False)
    s = admin_settings()
    # Opt-out by decision (ADR 075 v2.1 §10); the card in the admin GUI announces it.
    assert (s.news, s.news_count, s.edition) == (True, True, "full")


def test_one_attempt_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two checks at once (the job and, in 2b, a button) never overlap (#135 review)."""
    import threading
    import time

    job = make_job(MemoryStore(), Clock(START), [])
    running, peak = 0, 0
    guard = threading.Lock()

    def slow_attempt(*a: Any, **kw: Any) -> tuple[State, str]:
        nonlocal running, peak
        with guard:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with guard:
            running -= 1
        return State(first_due=START), "ok"

    monkeypatch.setattr(job_mod.news, "attempt", slow_attempt)

    async def both() -> None:
        await asyncio.gather(job.check(State(first_due=START)), job.check(State(first_due=START)))

    asyncio.run(both())
    assert peak == 1


def test_store_failing_inside_attempts_never_loops(monkeypatch: pytest.MonkeyPatch) -> None:
    """hacore.news.attempt returns the old state on a store error (#162 review N1)."""
    clock, store = Clock(START), MemoryStore()
    audit: list[tuple[str, dict[str, Any]]] = []
    job = make_job(store, clock, audit)
    calls: list[datetime] = []

    def failing_attempt(store_: Any, initial: State, now: datetime, **kw: Any) -> tuple[State, str]:
        calls.append(now)
        if len(calls) >= 5:
            raise Stop
        return initial, "store unavailable"

    monkeypatch.setattr(job_mod.news, "attempt", failing_attempt)
    with pytest.raises(Stop):
        asyncio.run(job.run())
    gaps = [b - a for a, b in itertools.pairwise(calls)]
    assert all(g >= job_mod.ERROR_PAUSE for g in gaps)


@pytest.mark.parametrize("enabled", [False, True])
def test_lifespan_starts_the_job_only_when_on(
    enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.testclient import TestClient

    started: list[NewsJob] = []
    cancelled: list[NewsJob] = []

    async def fake_run(self: NewsJob) -> None:
        started.append(self)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(self)
            raise

    monkeypatch.setattr(NewsJob, "run", fake_run)
    app = AdminApp(admin_settings(news=enabled), data=None, audit=MemoryAudit()).build()
    with TestClient(app):
        pass
    assert len(started) == (1 if enabled else 0)
    assert cancelled == started  # cancelled on shutdown
