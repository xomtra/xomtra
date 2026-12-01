"""Independent negative tests of "Check now" on the card News (ADR 075 v2.1 part 2b-2,
§8 to §10; the notification in Home Assistant is postponed until after the beta).

Written by a different session than the code (ADR 104), from ADR 075 and the public API
of the PR: ``POST /admin/news/check`` of ``AdminApp``, ``AdminApp.start_news``,
``NewsJob.check_now``/``check`` and ``hacore.news.store.PostgresNewsStore``.

The tests go through the real admin app (session sign-in, role gate, Sec-Fetch-Site and
Origin checks), the real job as ``start_news`` builds it, the real ``hacore.news.attempt``
and the real Postgres schema ``news`` as the admin role, against the local HTTPS server
for ``news.xomtra.com`` behind a CONNECT proxy of the earlier negative tests (PR 1b, 2a,
2b). The Postgres tests need ``XOMTRA_TEST_PG_DSN`` (a superuser); CI sets it.

A test marked ``xfail(strict=True)`` is a finding: it fails today and must start passing
once the code is fixed (then the author of the fix removes the marker, ADR 120 point 4).
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import random
import re
import sys
import threading
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hacore import news
from hacore.client import READ_COMMANDS
from hacore.news.schedule import State
from hacore.news.store import PostgresNewsStore, Switches
from xomtra_mcp.admin import app as app_mod
from xomtra_mcp.admin import news as job_mod
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.news import NewsJob

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "services/mcp-server/src/xomtra_mcp"
HACORE = REPO / "packages/hacore/src/hacore"


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec
    assert spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# The helpers of the 2b negative tests (real app, Sink, db) and through them of 2a (nn)
# and PR 1b (nf: HTTPS server behind a CONNECT proxy, throwaway keys, Postgres).
cn = _load("_news_negative_2b", Path(__file__).with_name("test_admin_news_card_negative.py"))
nn, nf = cn.nn, cn.nf
Sink, START = cn.Sink, nn.START
net = nn.net  # fixture
pg = nf.pg  # fixture
db = cn.db  # fixture: (superuser connect, PostgresNewsStore as the admin role)


def postgres[F: Callable[..., Any]](f: F) -> F:
    """Needs ``XOMTRA_TEST_PG_DSN`` (the marks of the 2b tests)."""
    out: F = cn.postgres(f)
    return out


NOW = START + timedelta(hours=2)
CHECK = "/admin/news/check"
FEED = "/v1/feed.json"
MARK = "x-xomtra-count"


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def with_job(
    store: PostgresNewsStore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    news_on: bool = True,
    count: bool = True,
    audit: Any = None,
    clock: Clock | None = None,
) -> tuple[AdminApp, Any, Any, NewsJob | None]:
    """The real app with the job ``start_news`` builds on the real store (the app has no
    audit DSN in tests, so ``build_job`` gets a placeholder DSN and our connection)."""
    app, asgi, sink = cn.make_app(store, news=news_on, news_count=count, audit=audit)
    real = job_mod.build_job
    monkeypatch.setattr(job_mod, "connector", lambda dsn: store._connect)
    monkeypatch.setattr(
        app_mod, "build_job", lambda dsn, *a, **kw: real(dsn or "postgresql://test", *a, **kw)
    )
    job = asyncio.run(app.start_news())
    if job is not None:
        c = clock or Clock()
        job.clock, job.rng = c, random.Random(5)  # noqa: S311 - reproducible
        app.news.clock = c
        store.load(State(first_due=START - timedelta(days=1)))  # due long ago
    return app, asgi, sink, job


def press(app: AdminApp, asgi: Any, user: str = "u-admin", n: int = 1, **kw: Any) -> list[Any]:
    """``n`` presses at the same time (one event loop, like several tabs or sessions)."""

    async def all_() -> list[Any]:
        return list(
            await asyncio.gather(*(cn.call(app, asgi, user, "POST", CHECK, **kw) for _ in range(n)))
        )

    return asyncio.run(all_())


def feed_requests(n: Any) -> list[Any]:
    return [s for s in n.seen if s.path == FEED]


def marks(n: Any) -> list[str]:
    return [s.path for s in n.seen if any(k.lower() == MARK for k, _ in s.headers)]


def tools(sink: Any, *names: str) -> list[str]:
    return [r.tool for r in sink.records if r.tool in {f"admin:{n}" for n in names}]


# --- 1. XOMTRA_NEWS=false and the switches of the admin GUI cannot be bypassed (§10) ---


@postgres
@pytest.mark.parametrize("count", [True, False])
def test_news_false_refuses_check_now_without_audit_job_or_network(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch, count: bool
) -> None:
    _, store = db
    store.set_switches(Switches(True, True), "earlier-admin")  # a stored "on" changes nothing
    app, asgi, sink, job = with_job(store, monkeypatch, news_on=False, count=count)
    assert job is None
    page = asyncio.run(cn.call(app, asgi, "u-admin", "GET", "/admin/"))
    assert CHECK not in page.text
    for resp in press(app, asgi, n=5) + press(app, asgi, data={"news": "1"}):
        assert resp.status_code == 409
    assert tools(sink, "news_check_now", "news_attempt", "news_check") == []
    assert net.seen == []
    assert net.connects == []


@postgres
def test_no_job_means_no_check_even_with_the_channel_on(db: Any, net: Any) -> None:
    """Channel on in the configuration, but no job in this process (no database)."""
    _, store = db
    app, asgi, sink = cn.make_app(store)  # start_news never ran
    for resp in press(app, asgi, n=3):
        assert resp.status_code == 409
    assert tools(sink, "news_attempt", "news_check") == []
    assert net.seen == []
    assert net.connects == []


@postgres
def test_off_in_the_admin_check_now_sends_nothing_and_offers_no_button(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    store.set_switches(Switches(False, False), "u-admin")
    app, asgi, sink, job = with_job(store, monkeypatch)
    assert job is not None
    page = asyncio.run(cn.call(app, asgi, "u-admin", "GET", "/admin/"))
    assert CHECK not in page.text
    for resp in press(app, asgi, n=6):  # a hand-made POST, the button is not shown
        assert resp.status_code < 500
    assert net.seen == []
    assert net.connects == []
    assert tools(sink, "news_attempt", "news_check") == []
    assert set(tools(sink, "news_check_now")) == {"admin:news_check_now"}  # still audited


@postgres
def test_turned_off_in_the_admin_after_a_press_the_next_press_sends_nothing(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    app, asgi, _, _ = with_job(store, monkeypatch)
    press(app, asgi)  # the server has no file: a failure, more attempts left today
    assert len(feed_requests(net)) == 1
    assert (
        asyncio.run(cn.call(app, asgi, "u-admin", "POST", "/admin/news", data={})).status_code
        == 303
    )
    press(app, asgi, n=4)
    assert len(feed_requests(net)) == 1


@postgres
@pytest.mark.parametrize(("config", "admin"), [(False, True), (True, False)])
def test_count_off_anywhere_keeps_the_mark_off_check_now(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch, config: bool, admin: bool
) -> None:
    _, store = db
    store.set_switches(Switches(True, admin), "u-admin")
    app, asgi, _, _ = with_job(store, monkeypatch, count=config)
    press(app, asgi)
    press(app, asgi)
    assert len(feed_requests(net)) == 2
    assert marks(net) == []


@postgres
@pytest.mark.parametrize("break_it", ["drop", "revoke"])
def test_unreadable_switches_mean_no_request_on_check_now(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch, break_it: str
) -> None:
    connect, store = db
    app, asgi, sink, _ = with_job(store, monkeypatch)
    sql = {
        "drop": "DROP TABLE news.setting",
        "revoke": f"REVOKE ALL ON news.setting FROM {cn.ADMIN_ROLE}",
    }[break_it]
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(sql)
    for resp in press(app, asgi, n=3):
        assert resp.status_code == 503
    assert net.seen == []
    assert net.connects == []
    assert tools(sink, "news_attempt") == []


# --- 2. At most 4 requests a day, however it is pressed (§9) ---------------------------


@postgres
def test_many_presses_against_a_failing_server_give_four_requests(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    app, asgi, _, _ = with_job(store, monkeypatch)  # the server answers 404: failures
    for _ in range(12):
        press(app, asgi)
    assert len(feed_requests(net)) == 4
    assert len(marks(net)) == 1  # the mark only until the first answer (§8)


@postgres
def test_simultaneous_presses_from_many_sessions_give_four_requests(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    app, asgi, _, _ = with_job(store, monkeypatch)
    resps = press(app, asgi, n=25)  # every call signs in anew: 25 sessions at once
    assert {r.status_code for r in resps} == {200}
    assert len(feed_requests(net)) == 4
    press(app, asgi, n=10)
    assert len(feed_requests(net)) == 4


@postgres
def test_a_success_ends_the_day_for_every_later_press(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    net.serve(nf.signed(nn.doc(100, NOW)))
    app, asgi, _, _ = with_job(store, monkeypatch)
    press(app, asgi)
    press(app, asgi, n=10)
    assert len(feed_requests(net)) == 1
    assert len(marks(net)) == 1


@postgres
def test_presses_and_the_scheduled_attempt_together_stay_within_four(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run loop calls ``check`` with its own copy of the state, which a press has
    made stale; the stored state must still decide."""
    _, store = db
    app, asgi, _, job = with_job(store, monkeypatch)
    assert job is not None
    stale = State(first_due=START - timedelta(days=1))  # what the loop loaded at start

    async def both() -> None:
        presses = [cn.call(app, asgi, "u-admin", "POST", CHECK) for _ in range(6)]
        loop_checks = [job.check(stale) for _ in range(6)]
        await asyncio.gather(*presses, *loop_checks)

    asyncio.run(both())
    assert len(feed_requests(net)) == 4
    asyncio.run(job.check(stale))
    assert len(feed_requests(net)) == 4


@postgres
def test_a_restart_does_not_reset_the_daily_limit(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    for _ in range(3):  # three admin processes one after another, the same day
        app, asgi, _, _ = with_job(store, monkeypatch)
        press(app, asgi, n=3)
    assert len(feed_requests(net)) == 4


@postgres
def test_the_next_utc_day_allows_four_more_and_no_more(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    clock = Clock(datetime(2026, 12, 3, 23, 50, tzinfo=UTC))
    app, asgi, _, _ = with_job(store, monkeypatch, clock=clock)
    for _ in range(6):
        press(app, asgi)
    assert len(feed_requests(net)) == 4
    clock.now = datetime(2026, 12, 4, 0, 5, tzinfo=UTC)
    for _ in range(6):
        press(app, asgi)
    assert len(feed_requests(net)) == 8
    assert len(marks(net)) == 2  # one a day


@postgres
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N215-1: the guard 'today's attempts are over' fails open when only its own "
    "read of the state fails; attempt() reads again and does not check done_day",
)
def test_a_failed_read_of_the_guard_does_not_add_a_fifth_request(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database that drops one read (a restart of Postgres, a full connection pool):
    after today's 4 attempts a press must still send nothing."""
    _, store = db
    app, asgi, _, job = with_job(store, monkeypatch)
    assert job is not None
    for _ in range(4):
        press(app, asgi)
    assert len(feed_requests(net)) == 4
    real_load = job.store.load
    calls = [0]

    def flaky_load(initial: State) -> Any:
        calls[0] += 1
        if calls[0] % 3 == 2:  # one read in three is lost
            raise RuntimeError("connection lost")
        return real_load(initial)

    monkeypatch.setattr(job.store, "load", flaky_load)
    for _ in range(3):
        press(app, asgi)
    assert len(feed_requests(net)) == 4


@postgres
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N215-2: two admin processes on one database: reading the state and storing "
    "the claimed attempt are not one transaction, the per-process lock does not help",
)
def test_two_admin_processes_together_stay_within_four(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart overlap or two admin containers on one database: both read the state
    before either stores its attempt."""
    connect, _ = db
    stores = [PostgresNewsStore(cn.admin_connect(connect)) for _ in range(2)]
    gate = threading.Barrier(2, timeout=10)
    loaded = threading.local()
    met: list[bool] = []

    def gated(store: Any) -> Callable[[State], Any]:
        real = store.load

        def load(initial: State) -> Any:
            out = real(initial)
            if getattr(loaded, "inside_attempt", False):
                try:
                    gate.wait()  # both processes have read the state; now both claim
                    met.append(True)
                except threading.BrokenBarrierError:
                    met.append(False)
            return out

        return load

    real_attempt = news.attempt

    def attempt(*a: Any, **kw: Any) -> Any:
        loaded.inside_attempt = True
        try:
            return real_attempt(*a, **kw)
        finally:
            loaded.inside_attempt = False

    monkeypatch.setattr(news, "attempt", attempt)
    apps = []
    for store in stores:
        app, asgi, _, job = with_job(store, monkeypatch)
        assert job is not None
        monkeypatch.setattr(job.store, "load", gated(job.store))
        apps.append((app, asgi))

    def process(app: AdminApp, asgi: Any) -> None:
        for _ in range(4):
            press(app, asgi)

    threads = [threading.Thread(target=process, args=a) for a in apps]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    if not met or not all(met):  # the race was not set up: an error, never the finding
        raise RuntimeError(f"the two processes did not meet before their claims: {met}")
    assert len(feed_requests(net)) <= 4


# --- 3. The audit record comes first (§9, ADR 097) -------------------------------------


@postgres
def test_check_now_is_audited_before_anything_is_attempted(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    seen: list[tuple[int, int, list[Any]]] = []

    def look(record: Any) -> None:
        if record.tool == "admin:news_check_now" and record.outcome != "error":
            attempts = sum(1 for r in sink.records if r.tool == "admin:news_attempt")
            rows = nf._rows(store._connect, "SELECT last_attempt_at FROM news.feed_state")
            seen.append((len(net.connects), attempts, rows))

    sink = Sink(on_write=look)
    app, asgi, _, _ = with_job(store, monkeypatch, audit=sink)
    assert press(app, asgi)[0].status_code == 200
    assert seen == [(0, 0, [(None,)])]
    rec = next(r for r in sink.records if r.tool == "admin:news_check_now")
    assert rec.username == "u-admin"
    assert rec.decision == "allowed"
    order = tools(sink, "news_check_now", "news_attempt", "news_check")
    assert order == ["admin:news_check_now", "admin:news_attempt", "admin:news_check"]
    assert len(feed_requests(net)) == 1


@postgres
@pytest.mark.parametrize("down", ["admin:news_check_now", "admin:news_attempt"])
def test_audit_down_means_no_request(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch, down: str
) -> None:
    _, store = db
    sink = Sink(fail=lambda r: r.tool == down)
    app, asgi, _, _ = with_job(store, monkeypatch, audit=sink)
    for resp in press(app, asgi, n=3):
        assert resp.status_code == 503
    assert net.seen == []
    assert net.connects == []
    rows = nf._rows(store._connect, "SELECT failures, done_day FROM news.feed_state")
    assert rows == [(0, None)]  # no attempt was claimed either


# --- 4. Only the role Admin, only from the admin's own pages --------------------------


@postgres
def test_reader_cannot_check_and_the_refusal_is_audited(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    app, asgi, sink, _ = with_job(store, monkeypatch)
    page = asyncio.run(cn.call(app, asgi, "u-reader", "GET", "/admin/", follow_redirects=True))
    assert CHECK not in page.text
    for resp in press(app, asgi, "u-reader", n=3):
        assert resp.status_code == 403
    assert net.seen == []
    assert tools(sink, "news_attempt") == []
    denied = [r for r in sink.records if r.tool == "admin:news_check_now"]
    assert denied
    assert {r.outcome for r in denied} == {"denied"}


@postgres
@pytest.mark.parametrize(
    "headers",
    [
        {"sec-fetch-site": "cross-site"},
        {"sec-fetch-site": "same-site"},
        {"sec-fetch-site": "", "origin": "https://evil.example"},
    ],
)
def test_cross_site_check_is_refused(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    _, store = db
    app, asgi, sink, _ = with_job(store, monkeypatch)
    if headers.get("sec-fetch-site") == "":
        # no Sec-Fetch-Site at all (an older browser): the Origin decides
        async def no_fetch_site() -> Any:
            cookie = await app.start_session({"idp": "ha", "sub": "u-admin", "username": "a"})
            import httpx2

            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=asgi),
                base_url=cn.BASE,
                cookies={cn.SESSION_COOKIE: cookie},
            ) as client:
                return await client.post(CHECK, headers={"origin": headers["origin"]})

        resps = [asyncio.run(no_fetch_site())]
    else:
        resps = press(app, asgi, n=2, headers=headers)
    assert {r.status_code for r in resps} == {403}
    assert net.seen == []
    assert tools(sink, "news_check_now", "news_attempt") == []


@postgres
def test_get_and_signed_out_requests_check_nothing(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    app, asgi, sink, _ = with_job(store, monkeypatch)
    assert asyncio.run(cn.call(app, asgi, "u-admin", "GET", CHECK)).status_code == 405

    async def signed_out() -> Any:
        import httpx2

        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=asgi), base_url=cn.BASE
        ) as client:
            return await client.post(CHECK, headers=cn.SAME_ORIGIN)

    assert asyncio.run(signed_out()).status_code == 303  # to the sign-in
    assert net.seen == []
    assert tools(sink, "news_check_now", "news_attempt") == []


# --- 5. Nothing is written to Home Assistant (§5, maintainer 2026-12-01) --------------


def _runtime_sources() -> list[Path]:
    """Python, and the admin's JavaScript and data files the browser loads."""
    kinds = ("*.py", "*.js", "*.json", "*.html")
    return sorted(p for root in (SRC, HACORE) for k in kinds for p in root.rglob(k))


def test_no_runtime_code_calls_a_service_or_notification_of_home_assistant() -> None:
    pattern = re.compile(
        r"persistent_notification|call_service|/api/services|\bnotify\.|"
        r"/core/api|create_notification",
        re.IGNORECASE,
    )
    hits = [
        f"{p.relative_to(REPO)}:{n}"
        for p in _runtime_sources()
        for n, line in enumerate(p.read_text().splitlines(), 1)
        if pattern.search(line)
    ]
    assert hits == []


def test_the_allowlist_of_home_assistant_has_no_writing_command() -> None:
    writing = {c for c in READ_COMMANDS if re.search(r"call|create|update|delete|notif|fire", c)}
    assert writing == set()


def _imports(path: Path, package: list[str] | None = None) -> set[str]:
    """Absolute names of every import, relative ones resolved against the package."""
    if package is None:
        root = SRC.parent if path.is_relative_to(SRC) else HACORE.parent
        package = list(path.relative_to(root).with_suffix("").parts[:-1])
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            out.add(module)
            out |= {f"{module}.{a.name}" for a in node.names}
    return out


def test_the_import_scanner_resolves_relative_imports(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text("from ..client import HAClient\nfrom .. import client\n")
    found = _imports(probe, ["hacore", "news"])
    assert {"hacore.client.HAClient", "hacore.client"} <= found


@pytest.mark.parametrize(
    "path",
    [
        SRC / "admin/news.py",
        SRC / "admin/news_card.py",
        *sorted((HACORE / "news").glob("*.py")),
    ],
    ids=lambda p: p.name,
)
def test_the_news_code_cannot_reach_home_assistant(path: Path) -> None:
    bad = {
        i
        for i in _imports(path)
        if i.startswith(("hacore.client", "hacore.ha", "websockets", "httpx", "aiohttp"))
        or i.endswith(("HAClient", "ha_client"))
    }
    assert bad == set()


@postgres
def test_check_now_opens_no_connection_but_to_the_news_host(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At run time: every connection of a press goes to news.xomtra.com through the
    proxy, and the HA client is never used."""
    _, store = db
    used: list[str] = []
    import hacore.client as client_mod

    # every way the client opens a connection or sends a command (fails if one is renamed)
    for name in ("connect", "_send", "send_command"):
        assert hasattr(client_mod.HAClient, name), name
        monkeypatch.setattr(client_mod.HAClient, name, lambda *a, _n=name, **k: used.append(_n))
    app, asgi, _, _ = with_job(store, monkeypatch)
    press(app, asgi, n=3)
    assert net.connects
    assert {c.split()[1] for c, _ in net.connects} == {f"{nf.HOST}:443"}
    assert used == []
