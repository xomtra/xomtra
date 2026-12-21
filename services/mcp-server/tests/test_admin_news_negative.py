"""Independent negative tests of the news job in the admin (ADR 075 v2.1 part 2a, §6-§10).

Written by a different session than the code (ADR 104), from ADR 075 and the public API
of the PR: ``xomtra_mcp.admin.news`` (``NewsJob``, ``build_job``), ``AdminApp.start_news``,
``AdminSettings.news``/``news_count``, the add-on's ``xomtra-env`` and compose.

The network tests run the real job, the real ``hacore.news.attempt`` and the real opener
against a local HTTPS server for ``news.xomtra.com`` behind a local CONNECT proxy; the
server, the throwaway CA and the minisign signer come from the independent tests of PR 1b
(``packages/hacore/tests/test_news_negative_fetch.py``). Time is a fake clock; the job's
sleep advances it.

A test marked ``xfail(strict=True)`` is a finding: it fails today and must start passing
once the code is fixed (then the marker goes).
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from hacore import news
from hacore.news.feed import Trust, trust_after
from hacore.news.schedule import State
from hacore.news.store import Switches
from xomtra_mcp.admin import news as job_mod
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.news import NewsJob
from xomtra_mcp.audit import AuditRecord

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "services/mcp-server/src/xomtra_mcp"


def _load_1b() -> Any:
    path = REPO / "packages/hacore/tests/test_news_negative_fetch.py"
    spec = importlib.util.spec_from_file_location("_news_negative_1b", path)
    assert spec
    assert spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


nf = _load_1b()
MARKER = "zz-secret-marker-7c1"
START = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)  # nf.NOW is 10:00 the same day
VERSION = "0.13.0"


class Stop(BaseException):
    """Ends ``NewsJob.run`` (not an ``Exception``, so the job does not catch it)."""


class Clock:
    def __init__(
        self,
        now: datetime = START,
        stop_after: int = 10_000,
        on_sleep: Callable[[datetime, int], None] | None = None,
    ) -> None:
        self.now = now
        self.slept: list[float] = []
        self.stop_after = stop_after
        self.on_sleep = on_sleep

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        if len(self.slept) > self.stop_after:
            raise Stop
        self.now += timedelta(seconds=seconds)
        if self.on_sleep is not None:
            self.on_sleep(self.now, len(self.slept))


class MemoryStore:
    """The NewsStore protocol in memory, with the trust update of PostgresNewsStore."""

    def __init__(self, state: State | None = None) -> None:
        self.state = state
        self.trust = Trust()
        self.results: list[str] = []
        self.fail_load = False

    def load(self, initial: State) -> tuple[State, Trust]:
        if self.fail_load:
            raise RuntimeError("store down")
        if self.state is None:
            self.state = initial
        return self.state, self.trust

    def save_attempt(
        self, state: State, now: datetime, result: str, feed: Any = None, **_: Any
    ) -> None:
        self.state = replace(state, slot_day=None, slot=None)  # the slot is not stored
        self.results.append(result)
        if feed is not None:
            self.trust = trust_after(self.trust, feed)


class Audit:
    """The job's audit callback; ``stop_at`` checks end the run."""

    def __init__(self, stop_at: int = 10_000, fail: set[str] | None = None) -> None:
        self.records: list[tuple[str, dict[str, Any]]] = []
        self.stop_at = stop_at
        self.fail = fail or set()

    async def __call__(self, tool: str, arguments: dict[str, Any]) -> None:
        if tool in self.fail:
            raise RuntimeError("audit database unavailable")
        self.records.append((tool, arguments))
        if sum(1 for t, _ in self.records if t == "news_check") >= self.stop_at:
            raise Stop

    def checks(self) -> list[dict[str, Any]]:
        return [a for t, a in self.records if t == "news_check"]


def job(store: Any, audit: Any, clock: Clock, *, count: bool = True) -> NewsJob:
    return NewsJob(
        store,
        audit,
        version=VERSION,
        edition="addon",
        count_enabled=count,
        clock=clock,
        rng=random.Random(7),  # noqa: S311 - reproducible schedule
        sleep=clock.sleep,
        # both ticked by an administrator (the count is opt-in, ADR 134 point 7A)
        switches=lambda: Switches(news=True, news_count=True),
    )


def run(j: NewsJob) -> None:
    with pytest.raises(Stop):
        asyncio.run(j.run())


def due_state() -> State:
    return State(first_due=START - timedelta(days=1))


def doc(seq: int, now: datetime, **over: Any) -> dict[str, Any]:
    d = nf.doc(seq, **over)
    d["issued"] = nf.iso(now - timedelta(hours=1))
    d["expires"] = nf.iso(now + timedelta(days=10))
    for item in d["items"]:
        item["published"] = nf.iso(now - timedelta(hours=1))
        item["expires"] = nf.iso(now + timedelta(days=30))
    return d


@pytest.fixture
def net(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    n = nf.Net(tmp_path, [nf.HOST])
    nf._env(monkeypatch, n)
    monkeypatch.setattr(news, "pinned", lambda: nf.KEYS)  # throwaway keys instead of k1/k2
    try:
        yield n
    finally:
        n.close()


def fresh(n: Any, first: int = 100) -> Callable[[datetime, int], None]:
    """Once the first file was fetched, the server has a new k1 file with a higher seq
    after every sleep."""

    def serve(now: datetime, i: int) -> None:
        if feed_requests(n):
            n.serve(nf.signed(doc(first + i, now)))

    return serve


def feed_requests(n: Any) -> list[Any]:
    return [s for s in n.seen if s.path == "/v1/feed.json"]


# --- 1. XOMTRA_NEWS=false sends nothing (ADR 075 §10) --------------------------------


def admin_settings(**kw: Any) -> AdminSettings:
    values: dict[str, Any] = {
        "auth_mode": "none",
        "audit_pg_host": "db",
        "audit_admin_password": SecretStr("p"),
    }
    values.update(kw)
    return AdminSettings(**values)


class MemoryAudit:
    def __init__(self) -> None:
        self.records: list[AuditRecord] = []

    async def write(self, record: AuditRecord) -> None:
        self.records.append(record)


@pytest.mark.parametrize("value", ["false", "False", "FALSE", "0", "no", "off", "n", "f"])
def test_every_false_spelling_in_the_environment_turns_the_channel_off(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XOMTRA_NEWS", value)
    assert admin_settings().news is False


@pytest.mark.parametrize("value", ["nein", "disabled", "false!", "2", "-1", "fals"])
def test_an_unreadable_value_never_means_on(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A typo must not quietly turn the channel on: the admin refuses to start instead."""
    monkeypatch.setenv("XOMTRA_NEWS", value)
    with pytest.raises(ValidationError):
        admin_settings()


def _guard_network_and_db(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def record(name: str) -> Any:
        def f(*a: Any, **kw: Any) -> Any:
            calls.append(name)
            raise AssertionError(f"{name} called with XOMTRA_NEWS=false")

        return f

    import socket

    monkeypatch.setattr(socket, "create_connection", record("socket.create_connection"))
    monkeypatch.setattr(socket.socket, "connect", record("socket.connect"))
    monkeypatch.setattr(job_mod, "connector", record("news store connect"))
    monkeypatch.setattr(job_mod, "PostgresNewsStore", record("PostgresNewsStore"))
    monkeypatch.setattr(job_mod.news, "attempt", record("hacore.news.attempt"))
    monkeypatch.setattr(news.fetch, "download", record("hacore.news.fetch.download"))
    monkeypatch.setattr(NewsJob, "run", record("NewsJob.run"))
    return calls


def test_news_false_starts_no_job_and_touches_neither_network_nor_news_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the admin's real lifespan: nothing is built, opened or scheduled."""
    from starlette.testclient import TestClient

    calls = _guard_network_and_db(monkeypatch)
    audit = MemoryAudit()
    app = AdminApp(admin_settings(news=False, news_count=True), data=None, audit=audit).build()
    with TestClient(app):
        pass
    assert calls == []
    assert [r.tool for r in audit.records] == ["admin:news_config"]
    assert audit.records[0].arguments == {"news": False, "news_count": True}


def test_news_false_holds_whatever_the_news_store_says(monkeypatch: pytest.MonkeyPatch) -> None:
    """``env AND admin`` (§10): with ``false`` in the configuration nothing reads the
    stored state (an overdue attempt, a toggle a later PR may store) at all. The guard
    makes building the news store or connecting to it fail the test."""
    calls = _guard_network_and_db(monkeypatch)
    for count in (True, False):
        audit = MemoryAudit()
        app = AdminApp(admin_settings(news=False, news_count=count), data=None, audit=audit)
        assert asyncio.run(app.start_news()) is None
    assert calls == []


def test_news_false_starts_nothing_even_when_its_audit_record_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _guard_network_and_db(monkeypatch)

    class DownAudit:
        async def write(self, record: AuditRecord) -> None:
            raise RuntimeError("audit down")

    app = AdminApp(admin_settings(news=False), data=None, audit=DownAudit())
    assert asyncio.run(app.start_news()) is None
    assert calls == []


def test_only_start_news_builds_the_job_and_it_passes_the_configuration() -> None:
    """Static guard for later PRs (2b "check now"): no other code path in the admin
    creates the job or runs an attempt, so ``XOMTRA_NEWS=false`` cannot be bypassed.
    Any call named like the channel's entry points counts, however it was imported."""
    names = {"NewsJob", "build_job", "attempt", "download"}
    app_tree = ast.parse((SRC / "admin/app.py").read_text(encoding="utf-8"))
    (start,) = [
        n
        for n in ast.walk(app_tree)
        if isinstance(n, ast.AsyncFunctionDef | ast.FunctionDef) and n.name == "start_news"
    ]
    (call,) = [
        n for n in ast.walk(start) if isinstance(n, ast.Call) and ast.unparse(n.func) == "build_job"
    ]
    kws = {k.arg: ast.unparse(k.value) for k in call.keywords}
    assert kws.get("enabled") == "s.news"
    assert kws.get("count_enabled") == "s.news_count"
    allowed = {("admin/app.py", call.lineno)}
    offenders = []
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        if rel == "admin/news.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if name in names and (rel, node.lineno) not in allowed:
                offenders.append(f"{rel}:{node.lineno} {ast.unparse(fn)}")
    assert offenders == []


def _xomtra_env(tmp_path: Path, options: str) -> dict[str, str]:
    """Runs the add-on's real ``xomtra-env`` with its two input files moved to tmp."""
    if shutil.which("sh") is None:
        pytest.skip("needs sh")
    script = (REPO / "addon/xomtra/rootfs/usr/local/bin/xomtra-env").read_text()
    (tmp_path / "secrets.env").write_text("DUCKLAKE_PG_PASSWORD=a\nOPS_PG_PASSWORD=b\n")
    (tmp_path / "options.json").write_text(options)
    script = script.replace("/data/secrets.env", str(tmp_path / "secrets.env"))
    script = script.replace("/data/options.json", str(tmp_path / "options.json"))
    (tmp_path / "xomtra-env").write_text(script)
    out = subprocess.run(  # noqa: S603 - fixed arguments
        ["sh", "-c", f'. "{tmp_path / "xomtra-env"}" && env'],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": os.environ["PATH"]},
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


@pytest.mark.parametrize(
    ("options", "news_on", "count_on"),
    [
        ('{"news": false, "news_count": true}', False, True),
        ('{"news": false, "news_count": false}', False, False),
        ('{"news": true, "news_count": false}', True, False),
        ("{}", True, True),  # defaults: on (MD 2026-11-29)
    ],
)
def test_addon_options_reach_the_admin_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    options: str,
    news_on: bool,
    count_on: bool,
) -> None:
    env = _xomtra_env(tmp_path, options)
    for name in ("XOMTRA_NEWS", "XOMTRA_NEWS_COUNT", "XOMTRA_EDITION"):
        monkeypatch.setenv(name, env[name])
    s = admin_settings()
    assert (s.news, s.news_count, s.edition) == (news_on, count_on, "lite")


def test_compose_passes_both_switches_only_to_the_admin() -> None:
    text = (REPO / "deploy/compose/compose.yaml").read_text()
    services = re.split(r"\n  (?=[a-z][\w-]*:\n)", text.split("\nservices:\n", 1)[1])
    holders = [s.split(":", 1)[0] for s in services if "XOMTRA_NEWS" in s]
    assert holders == ["admin"]
    # A value set in .env goes through unchanged; only an unset or empty one is "true".
    # Default on is the recorded exception from fail-closed (ADR 075 v2.1 §10, confirmed
    # by the maintainer, docs/security.md §13); this pins it so a change is deliberate.
    assert "XOMTRA_NEWS: ${XOMTRA_NEWS:-true}" in text
    assert "XOMTRA_NEWS_COUNT: ${XOMTRA_NEWS_COUNT:-true}" in text


# --- 2. What leaves the process when the job runs (ADR 075 §7, §8) -------------------


def test_count_off_never_sends_the_mark_over_days(net: Any) -> None:
    """The real job and the real wire: four days, no count mark, only version+edition."""
    clock, store, audit = Clock(on_sleep=fresh(net)), MemoryStore(due_state()), Audit(stop_at=4)
    net.serve(nf.signed(doc(9, clock.now)))
    run(job(store, audit, clock, count=False))
    assert all(a["result"].startswith("ok seq=") for a in audit.checks())
    assert (clock.now.date() - START.date()).days == 3  # four attempts, one a day
    assert len(feed_requests(net)) == 4
    for i, seen in enumerate(net.seen):
        names = {k.lower() for k, _ in seen.headers}
        assert "x-xomtra-count" not in names
        assert names <= nf.ALLOWED_HEADERS
        assert net.header(i, "User-Agent") == [f"xomtra/{VERSION} (addon)"]
    assert {c for c, _ in net.connects} == {f"CONNECT {nf.HOST}:443"}


def test_count_on_sends_the_mark_once_a_day_and_never_with_the_signature(net: Any) -> None:
    clock, store, audit = Clock(on_sleep=fresh(net)), MemoryStore(due_state()), Audit(stop_at=3)
    net.serve(nf.signed(doc(9, clock.now)))
    run(job(store, audit, clock, count=True))
    marks = [s.path for s in net.seen if any(k.lower() == "x-xomtra-count" for k, _ in s.headers)]
    assert marks == ["/v1/feed.json"] * 3  # one per day, three days
    assert len(feed_requests(net)) == 3


def test_count_mark_is_not_repeated_after_a_restart_the_same_day(net: Any) -> None:
    """A second admin process (restart, upgrade) on the same stored state."""
    store = MemoryStore(due_state())
    net.serve(nf.signed(doc(9, START)))
    run(job(store, Audit(stop_at=1), Clock(), count=True))
    net.serve(nf.signed(doc(10, START)))
    store.state = replace(store.state, done_day=None)  # e.g. the admin asks again (2b)
    run(job(store, Audit(stop_at=1), Clock(START + timedelta(hours=1)), count=True))
    marks = [
        s for s in feed_requests(net) if any(k.lower() == "x-xomtra-count" for k, _ in s.headers)
    ]
    assert len(feed_requests(net)) == 2
    assert len(marks) == 1


# --- 3. Only the admin connects (ADR 075 §6) -----------------------------------------


def test_mcp_and_ingest_entry_points_do_not_load_the_news_channel() -> None:
    code = (
        "import sys, xomtra_mcp.__main__, xomtra_mcp.server, xomtra_ingest.__main__\n"
        "print(sorted(m for m in sys.modules if m.startswith(('hacore.news', "
        "'xomtra_mcp.admin'))))"
    )
    out = subprocess.run(  # noqa: S603 - fixed arguments
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert out == "[]"


def test_the_job_module_is_imported_only_by_the_admin_app() -> None:
    pattern = re.compile(r"xomtra_mcp\.admin\.news|from xomtra_mcp\.admin import[^\n]*\bnews\b")
    users = sorted(
        p.relative_to(REPO).as_posix()
        for root in ("services", "packages")
        for p in (REPO / root).rglob("*.py")
        if "/tests/" not in p.as_posix() and pattern.search(p.read_text(encoding="utf-8"))
    )
    assert users == ["services/mcp-server/src/xomtra_mcp/admin/app.py"]


# --- 4. Overlapping attempts and revocation (ADR 075 §3, §9) -------------------------


def test_overlapping_checks_in_one_process_run_one_after_the_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active, peak, lock = [0], [0], threading.Lock()

    def slow_attempt(store: Any, state: State, now: datetime, **kw: Any) -> tuple[State, str]:
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return state, "ok seq=1 key=k1"

    monkeypatch.setattr(job_mod.news, "attempt", slow_attempt)
    j = job(MemoryStore(), Audit(), Clock())

    async def both() -> None:
        await asyncio.gather(*(j.check(due_state()) for _ in range(5)))

    asyncio.run(both())
    assert peak[0] == 1


def test_after_revocation_no_later_k1_file_is_accepted_over_days(net: Any) -> None:
    clock = Clock(on_sleep=fresh(net, first=30))  # k1, a higher seq after every sleep
    store, audit = MemoryStore(due_state()), Audit(stop_at=12)
    net.serve(nf.signed(doc(20, START, revoked_keys=["k1"]), key=nf.K2))
    run(job(store, audit, clock))
    results = [a["result"] for a in audit.checks()]
    assert results[0] == "ok seq=20 key=k2"
    assert all(r.startswith("refused:") for r in results[1:]), results
    assert store.trust.revoked == frozenset({"k1"})
    # Refused files are retried at most 3 times a day (§8): 4 attempts a day at most.
    days = (clock.now.date() - START.date()).days + 1
    assert len(feed_requests(net)) <= 4 * days


# --- 5. Database and audit down (ADR 075 §9, checklist 1 and 6) ----------------------


def test_store_down_before_the_first_load_pauses_and_sends_nothing(net: Any) -> None:
    store = MemoryStore()
    store.fail_load = True
    clock = Clock(stop_after=5)
    run(job(store, Audit(), clock))
    assert net.seen == []
    assert set(clock.slept) == {job_mod.ERROR_PAUSE.total_seconds()}


def test_store_unreadable_later_does_not_loop_without_pause() -> None:
    clock, store = Clock(stop_after=1_000), MemoryStore(due_state())
    audit = Audit(stop_at=50)
    j = job(store, audit, clock)
    real_load = store.load

    def load_once(initial: State) -> tuple[State, Trust]:
        store.load = lambda _i: (_ for _ in ()).throw(RuntimeError("too many clients"))  # type: ignore[method-assign]
        return real_load(initial)

    store.load = load_once  # type: ignore[method-assign]
    run(j)
    results = [a["result"] for a in audit.checks()]
    assert results[0] == "store unavailable"
    # 50 attempts must take at least as long as the 15 min error pause between them.
    assert clock.now - START >= 49 * job_mod.ERROR_PAUSE


def test_store_unreadable_later_sends_nothing(net: Any) -> None:
    """N1: the loop does not reach the network (no trust, no download)."""
    store = MemoryStore(due_state())
    real_load = store.load
    calls = [0]

    def load(initial: State) -> tuple[State, Trust]:
        calls[0] += 1
        if calls[0] > 1:
            raise RuntimeError("too many clients")
        return real_load(initial)

    store.load = load  # type: ignore[method-assign]
    run(job(store, Audit(stop_at=20), Clock()))
    assert net.seen == []


def test_no_request_leaves_with_the_whole_audit_down(net: Any) -> None:
    """N2 (fixed in #162): with the audit down after the start record, nothing leaves."""
    net.serve(nf.signed(doc(9, START)))
    clock = Clock(stop_after=10)
    audit = Audit(fail={"news_attempt", "news_check"})
    run(job(MemoryStore(due_state()), audit, clock))
    assert ("news_config", {"news": True, "news_count": True, "edition": "addon"}) in audit.records
    assert net.seen == []
    assert net.connects == []


@pytest.mark.parametrize("down", [set(), {"news_check"}])
def test_every_request_has_a_stored_attempt_record_before_it(net: Any, down: set[str]) -> None:
    """N2: each attempt that reaches the network was audited before it started."""
    clock = Clock(on_sleep=fresh(net), stop_after=200)
    net.serve(nf.signed(doc(9, START)))
    audit = Audit(fail=down)
    seen_at_record: list[int] = []
    write = audit.__call__

    async def recording(tool: str, arguments: dict[str, Any]) -> None:
        if tool == "news_attempt":
            seen_at_record.append(len(feed_requests(net)))
        await write(tool, arguments)

    run(job(MemoryStore(due_state()), recording, clock))
    attempts = [a for t, a in audit.records if t == "news_attempt"]
    assert attempts
    assert set(attempts[0]) == {"edition", "count_enabled"}
    assert len(feed_requests(net)) <= len(attempts)
    # The record of attempt n is written while the server has seen n-1 feed requests.
    assert seen_at_record == list(range(len(seen_at_record)))


def test_audit_down_at_check_does_not_repeat_the_attempt_the_same_day(net: Any) -> None:
    """N2: the state was stored, so a failed result record causes no retry storm:
    with an accepted file at most one attempt a UTC day, over several days."""
    clock = Clock(on_sleep=fresh(net), stop_after=300)
    net.serve(nf.signed(doc(9, START)))
    audit = Audit(fail={"news_check"})
    days: list[Any] = []

    async def recording(tool: str, arguments: dict[str, Any]) -> None:
        if tool == "news_attempt":
            days.append(clock.now.date())
        await audit(tool, arguments)

    run(job(MemoryStore(due_state()), recording, clock))
    assert (clock.now.date() - START.date()).days >= 3
    assert len(days) == len(set(days))  # one attempt per day
    assert len(feed_requests(net)) == len(days)


def test_audit_down_at_start_never_reaches_the_network(net: Any) -> None:
    net.serve(nf.signed(doc(9, START)))
    clock = Clock(stop_after=10)
    run(job(MemoryStore(due_state()), Audit(fail={"news_config"}), clock))
    assert net.seen == []
    assert set(clock.slept) == {job_mod.ERROR_PAUSE.total_seconds()}


# --- 6. Nothing of the file reaches the audit or the log (ADR 075 §6, §9) -------------


def _bad_files() -> list[tuple[str, Any]]:
    good = doc(9, START)
    signed_bad_id = nf.signed(doc(9, START, item_id=MARKER))
    bad_severity = doc(9, START)
    bad_severity["items"][0]["severity"] = MARKER
    bad_latest = doc(9, START, latest={"stable": MARKER})
    unsigned = nf.Files(nf.json.dumps(doc(9, START, title=MARKER)).encode(), b"x")
    sig_comment = nf.signed(good, comment=f"xomtra-news-v1 seq=9 {MARKER}")
    untrusted = nf.signed(doc(9, START, title=MARKER))
    untrusted = nf.Files(
        untrusted.feed, untrusted.signature.replace(b"untrusted comment: x", MARKER.encode())
    )
    attacker = nf.SecretKey("k1")
    return [
        ("bad id", signed_bad_id),
        ("bad severity", nf.signed(bad_severity)),
        ("bad latest", nf.signed(bad_latest)),
        ("unsigned", unsigned),
        ("trusted comment", sig_comment),
        ("untrusted comment", untrusted),
        ("attacker key", nf.signed(doc(9, START, title=MARKER), key=attacker)),
        ("not json", nf.Files(MARKER.encode() * 10, b"y")),
        ("good with marker", nf.signed(doc(9, START, title=MARKER))),
    ]


@pytest.mark.parametrize(("name", "files"), _bad_files())
def test_no_content_of_the_file_reaches_audit_or_log(
    net: Any, caplog: pytest.LogCaptureFixture, name: str, files: Any
) -> None:
    caplog.set_level(logging.DEBUG)
    net.serve(files)
    audit = Audit(stop_at=1)
    run(job(MemoryStore(due_state()), audit, Clock()))
    text = repr(audit.records) + caplog.text
    assert MARKER not in text, name
    assert MARKER.encode() not in repr(audit.records).encode()
    (check,) = audit.checks()
    assert len(check["result"]) <= 80
    assert set(check) == {"result", "edition"}


def test_server_reason_phrase_and_headers_do_not_reach_audit_or_log(
    net: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    net.routes["/v1/feed.json"] = nf.Reply(
        status=503, body=MARKER.encode(), headers={"X-Debug": MARKER, "Retry-After": MARKER}
    )
    audit = Audit(stop_at=1)
    run(job(MemoryStore(due_state()), audit, Clock()))
    assert MARKER not in repr(audit.records) + caplog.text
    assert audit.checks()[0]["result"] == "download failed: HTTP 503"


# --- 7. A forged or hostile server (ADR 075 §3, §8, §9) ------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        nf.Reply(status=500),
        nf.Reply(status=302, headers={"Location": "https://evil.example/"}),
        nf.Reply(body=b"{}"),
        nf.Reply(body=b"x" * 300_000),
    ],
    ids=["500", "redirect", "unsigned-json", "too-large"],
)
def test_hostile_server_gets_at_most_four_attempts_a_day_and_changes_nothing(
    net: Any, reply: Any
) -> None:
    net.routes["/v1/feed.json"] = reply
    net.routes["/v1/feed.json.minisig"] = nf.Reply(body=b"untrusted comment: x\n")
    clock, store = Clock(stop_after=200), MemoryStore(due_state())
    run(job(store, Audit(), clock))
    days = (clock.now.date() - START.date()).days + 1
    assert days >= 3
    assert len(feed_requests(net)) <= 4 * days
    assert store.trust == Trust()
    assert all(not r.startswith("ok") for r in store.results)
    assert {c for c, _ in net.connects} == {f"CONNECT {nf.HOST}:443"}


def test_rollback_to_an_older_signed_file_is_refused_by_the_running_job(net: Any) -> None:
    old = nf.signed(doc(5, START))
    clock = Clock(on_sleep=lambda now, n: net.serve(old) if feed_requests(net) else None)
    store, audit = MemoryStore(due_state()), Audit(stop_at=3)
    net.serve(nf.signed(doc(9, START)))
    run(job(store, audit, clock))
    results = [a["result"] for a in audit.checks()]
    assert results[0] == "ok seq=9 key=k1"
    assert all(r.startswith("refused:") for r in results[1:])
    assert store.trust.max_seq == {"k1": 9}


# --- 8. Two admin jobs on one database (restart overlap, a later "check now") -------
# Two jobs with their own stores and connections, in threads of one test process.

pg = nf.pg  # the Postgres fixture of PR 1b: a fresh database with the audit migrations


@pytest.mark.postgres
@nf.needs_pg
def test_overlapping_jobs_cannot_store_a_k1_file_after_a_revocation(
    pg: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-process lock does not cover two processes: job A loads the trust, job B
    stores the k2 file revoking k1, then A tries to store its k1 file (seq higher)."""
    from hacore.news.store import PostgresNewsStore

    connect, _ = pg
    k1 = nf.signed(doc(50, START))
    k2 = nf.signed(doc(20, START, revoked_keys=["k1"]), key=nf.K2)
    a_loaded, b_done = threading.Event(), threading.Event()

    def download(version: str, edition: str, *, count: bool, open_: Any = None) -> Any:
        if threading.current_thread().name.startswith("job-a"):
            a_loaded.set()
            assert b_done.wait(10)
            return k1
        return k2

    monkeypatch.setattr(news, "download", download)
    monkeypatch.setattr(news, "pinned", lambda: nf.KEYS)
    audit_a, audit_b = Audit(), Audit()
    job_a = job(PostgresNewsStore(connect), audit_a, Clock())
    job_b = job(PostgresNewsStore(connect), audit_b, Clock())

    def run_a() -> None:
        asyncio.run(job_a.check(due_state()))

    # Run A's attempt in a named thread so download() can tell the two jobs apart.
    def attempt_by_name(*a: Any, **kw: Any) -> Any:
        name = "job-a" if a[0] is job_a.store else "job-b"
        out: list[Any] = []
        t = threading.Thread(target=lambda: out.append(real_attempt(*a, **kw)), name=name)
        t.start()
        t.join(20)
        return out[0]

    real_attempt = job_mod.news.attempt
    monkeypatch.setattr(job_mod.news, "attempt", attempt_by_name)
    ta = threading.Thread(target=run_a)
    ta.start()
    assert a_loaded.wait(10)
    asyncio.run(job_b.check(due_state()))
    b_done.set()
    ta.join(20)
    assert audit_b.checks()[0]["result"] == "ok seq=20 key=k2"
    assert not audit_a.checks()[0]["result"].startswith("ok"), audit_a.checks()
    rows = nf._rows(connect, "SELECT key_name, max_seq FROM news.key_state ORDER BY 1")
    assert ("k1", 50) not in rows
    assert nf._rows(connect, "SELECT key_name FROM news.revoked_key") == [("k1",)]
