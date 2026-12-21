"""Independent negative tests of the news job: restarts, a changed wall clock and a
database that stops taking writes (ADR 075 v2.1 part 2a, §8 and §9 "no storms").

Written by a different session than the code (ADR 104), as a follow-up of #164. The
job, ``hacore.news.attempt`` and ``PostgresNewsStore`` (as the admin role) are real;
the server for ``news.xomtra.com`` and the helpers come from ``test_admin_news_negative``
(and through it from the tests of PR 1b). Needs ``XOMTRA_TEST_PG_DSN``; CI sets it.

A test marked ``xfail(strict=True)`` is a finding: it fails today and must start passing
once the code is fixed (then the marker goes).
"""

from __future__ import annotations

import asyncio
import importlib.util
import itertools
import random
import sys
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hacore import news as hacore_news
from hacore.news.store import PostgresNewsStore, Switches
from xomtra_mcp.admin import news as job_mod


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec
    assert spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


nn = _load("_news_negative_2a_r", Path(__file__).with_name("test_admin_news_negative.py"))
nf = nn.nf
START, Stop = nn.START, nn.Stop
net = nn.net  # fixture
pg = nf.pg  # fixture
ADMIN_ROLE = nf.ROLES["audit_admin_user"]
MARK = "x-xomtra-count"
SEQ = itertools.count(10_000)  # a newer signed file after every sleep, across processes


def postgres(f: Any) -> Any:
    return pytest.mark.postgres(nf.needs_pg(f))


def admin_connect(connect: Callable[[], Any]) -> Callable[[], Any]:
    def c() -> Any:
        conn = connect()
        with conn.cursor() as cur:
            cur.execute(f"SET ROLE {ADMIN_ROLE}")
        conn.commit()
        return conn

    return c


def superuser(connect: Callable[[], Any], sql: str) -> None:
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(sql)


class Wall:
    """The wall clock of the machine; ``jump`` changes it like NTP or a suspend."""

    def __init__(self, now: datetime = START) -> None:
        self.now = now
        self.log: list[tuple[datetime, str]] = []

    def __call__(self) -> datetime:
        return self.now


class Life:
    """One admin process: the job runs until ``until`` (the process ends: restart)."""

    def __init__(self, wall: Wall, until: datetime, on_sleep: Callable[[], None]) -> None:
        self.wall, self.until, self.on_sleep = wall, until, on_sleep
        self.sleeps = 0

    async def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        assert self.sleeps < 10_000, "the job sleeps in a tight loop"
        assert seconds > 0, "a sleep of zero is a busy loop"
        target = self.wall.now + timedelta(seconds=seconds)
        if target >= self.until:
            self.wall.now = self.until
            raise Stop
        self.wall.now = target
        self.on_sleep()


def lives(
    store: PostgresNewsStore,
    net_: Any,
    monkeypatch: pytest.MonkeyPatch,
    wall: Wall,
    ends: list[datetime],
    *,
    count: bool = True,
    serve_fresh: bool = True,
    seed: int = 11,
) -> None:
    """One admin process after another, each built like ``AdminApp.start_news`` does
    (``build_job``), each ending at the next time in ``ends``."""
    monkeypatch.setattr(job_mod, "connector", lambda dsn: store._connect)

    def serve() -> None:
        if serve_fresh and nn.feed_requests(net_):
            net_.serve(nf.signed(nn.doc(next(SEQ), wall.now)))

    for i, until in enumerate(ends):
        job = job_mod.build_job(
            "postgresql://unused",
            nn.Audit(),
            enabled=True,
            count_enabled=count,
            version=nn.VERSION,
            xomtra_edition="lite",
        )
        assert job is not None
        life = Life(wall, until, serve)
        job.clock, job.sleep = wall, life.sleep
        job.rng = random.Random(seed + i)  # noqa: S311 - reproducible
        with pytest.raises(Stop):
            asyncio.run(job.run())


def per_day(net_: Any, times: list[datetime]) -> Counter[date]:
    return Counter(t.date() for t in times)


class Recorder:
    """The fake time of each request the server sees (the server has no clock here)."""

    def __init__(self, net_: Any, wall: Wall) -> None:
        self.feed: list[datetime] = []
        self.marked: list[datetime] = []
        self.net, self.wall, self.n = net_, wall, 0

    def update(self) -> None:
        for s in self.net.seen[self.n :]:
            if s.path == "/v1/feed.json":
                self.feed.append(self.wall.now)
                if any(k.lower() == MARK for k, _ in s.headers):
                    self.marked.append(self.wall.now)
        self.n = len(self.net.seen)


@pytest.fixture
def store(pg: tuple[Any, str]) -> tuple[Callable[[], Any], PostgresNewsStore]:
    connect, _ = pg
    store = PostgresNewsStore(admin_connect(connect))
    # An administrator ticked both boxes: the count is opt-in since ADR 134 point 7A.
    store.set_switches(Switches(news=True, news_count=True), "u-admin")
    return connect, store


def restart_every(minutes: int, days: int, start: datetime = START) -> list[datetime]:
    n = days * 24 * 60 // minutes
    return [start + timedelta(minutes=minutes * (i + 1)) for i in range(n)]


def watch(monkeypatch: pytest.MonkeyPatch, rec: Recorder) -> None:
    """Record the fake time of each request as it happens (the download is synchronous)."""
    real = hacore_news.attempt

    def attempt(*a: Any, **kw: Any) -> Any:
        out = real(*a, **kw)
        rec.update()
        return out

    monkeypatch.setattr(hacore_news, "attempt", attempt)


# --- 1. Restarts (upgrade, crash loop, host reboot) ----------------------------------


@postgres
@pytest.mark.parametrize("minutes", [7, 20, 61])
def test_restarts_never_add_requests_or_count_marks(
    store: Any, net: Any, monkeypatch: pytest.MonkeyPatch, minutes: int
) -> None:
    """A restart every few minutes for four days, server healthy: at most one download
    and one count mark per UTC day; the stored first start (1 to 24 h) still holds."""
    _, s = store
    wall = Wall()
    rec = Recorder(net, wall)
    watch(monkeypatch, rec)
    net.serve(nf.signed(nn.doc(99, wall.now)))
    lives(s, net, monkeypatch, wall, restart_every(minutes, 4))
    assert rec.feed, "never downloaded"
    assert min(rec.feed) >= START + timedelta(hours=1)
    assert max(per_day(net, rec.feed).values()) == 1
    assert max(per_day(net, rec.marked).values()) == 1


@postgres
@pytest.mark.parametrize("status", [500, 503, 404])
def test_restarts_with_a_failing_server_stay_within_four_a_day(
    store: Any, net: Any, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    _, s = store
    wall = Wall()
    rec = Recorder(net, wall)
    watch(monkeypatch, rec)
    net.routes["/v1/feed.json"] = nf.Reply(status)
    lives(s, net, monkeypatch, wall, restart_every(13, 3), serve_fresh=False)
    assert rec.feed
    assert max(per_day(net, rec.feed).values()) <= 4
    assert max(per_day(net, rec.marked).values()) == 1  # the server answered: counted


# --- 2. The database stops taking writes (disk full, read-only, a lost grant) ---------


@postgres
def test_writes_refused_without_restart_nothing_leaves(
    store: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail-closed (N162-5): the attempt is stored before the request;
    if that write fails, nothing is downloaded and no count mark is sent."""
    connect, s = store
    s.load(nn.due_state())
    superuser(connect, f"REVOKE UPDATE ON news.feed_state FROM {ADMIN_ROLE}")
    wall = Wall()
    rec = Recorder(net, wall)
    watch(monkeypatch, rec)
    net.serve(nf.signed(nn.doc(99, wall.now)))
    lives(s, net, monkeypatch, wall, [START + timedelta(days=4)])
    assert rec.feed == []
    assert net.seen == []
    assert net.connects == []


@postgres
def test_writes_refused_and_restarts_send_nothing(
    store: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postgres out of disk takes reads but refuses writes; the admin restarts hourly
    (a supervisor, an unrelated crash). ADR 075 §9: 1 to 4 requests a day, no storms."""
    connect, s = store
    s.load(nn.due_state())
    superuser(connect, f"REVOKE UPDATE ON news.feed_state FROM {ADMIN_ROLE}")
    wall = Wall()
    rec = Recorder(net, wall)
    watch(monkeypatch, rec)
    net.serve(nf.signed(nn.doc(99, wall.now)))
    lives(s, net, monkeypatch, wall, restart_every(60, 2))
    # N162-5 fixed fail-closed: nothing leaves at all, checked on the
    # server's side, not only through the recorder
    assert rec.feed == []
    assert net.seen == []
    assert net.connects == []


# --- 3. The wall clock jumps (suspend and resume, NTP correction) --------------------


@postgres
@pytest.mark.parametrize("jump", [timedelta(days=30), timedelta(days=400)])
def test_clock_jumping_forward_gives_one_download_not_a_burst(
    store: Any, net: Any, monkeypatch: pytest.MonkeyPatch, jump: timedelta
) -> None:
    _, s = store
    wall = Wall()
    rec = Recorder(net, wall)
    watch(monkeypatch, rec)
    net.serve(nf.signed(nn.doc(99, wall.now)))
    lives(s, net, monkeypatch, wall, [START + timedelta(days=2)])
    before = len(rec.feed)
    wall.now += jump  # resumed after a long suspend
    resumed = wall.now
    net.serve(nf.signed(nn.doc(next(SEQ), wall.now)))
    lives(s, net, monkeypatch, wall, [resumed + timedelta(days=2)], seed=99)
    after = [t for t in rec.feed[before:] if t < resumed + timedelta(hours=1)]
    assert len(after) <= 1
    assert max(per_day(net, rec.feed).values()) == 1


@postgres
def test_clock_jumping_back_gives_no_burst(
    store: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An NTP correction of two days back after a run with a wrong clock: still at most
    one download per (local) day, never several in a row. (Each repeated local day can
    send its count mark again: a double count the ADR accepts as rare, §8.)"""
    _, s = store
    wall = Wall()
    rec = Recorder(net, wall)
    watch(monkeypatch, rec)
    net.serve(nf.signed(nn.doc(99, wall.now)))
    lives(s, net, monkeypatch, wall, [START + timedelta(days=3)])
    back = wall.now - timedelta(days=2)
    wall.now = back
    net.serve(nf.signed(nn.doc(next(SEQ), wall.now)))
    n = len(rec.feed)
    lives(s, net, monkeypatch, wall, [back + timedelta(days=2)], seed=7)
    later = sorted(rec.feed[n:])
    assert all(b - a >= timedelta(hours=1) for a, b in itertools.pairwise(later))
    assert max(Counter(t.date() for t in later).values()) == 1  # one per local day
    assert len(later) <= 3
