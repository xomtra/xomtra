"""Independent negative tests of the second part of ADR 135 (#403): the run records of
every required part, the cards and the banner of the admin GUI. Written by another
session than the code (ADR 104).

The questions: does anyone but an admin learn from a page that data are out of date?
Can a page fail, wait or show text of the house or of an error because the age could not
be read? Does the record of the anomalies change anything that reads the correlations?
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import httpx2
import pytest

from hacore import anomalies, correlations
from hacore.lake import connect_local
from xomtra_mcp import freshness as freshness_mod
from xomtra_mcp.admin import analysis
from xomtra_mcp.admin.app import ALL_VIEWS, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.html import STALE_CAUSES
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.freshness import Freshness, Part
from xomtra_mcp.policy import Policy

from .test_admin import FakeEntra, make_app, sign_in
from .test_negative_freshness import (
    ADMIN,
    EXT,
    HIDDEN,
    INJECTION,
    OLD,
    READER,
    VISIBLE,
    D,
    H,
    House,
    M,
    access,
    ages,
    build,
    policy_with,
)

BASE = "https://mcp.example.org"
BANNER = "The data are not current."
SECRET = "/srv/lake/secret-path"  # stands for a path in an error of the lake
CARDS = ("Last processed state change", "Last analysis", "Catalog profiled")
NEW = dict.fromkeys(OLD, 20 * M)
SOURCE = Path(freshness_mod.__file__).parent
SMALL_PAGES = ("/admin/tokens", "/admin/connect")  # what every role may open


def record(house: House, *runs: tuple[str, int, timedelta]) -> House:
    """Replace the run record: (part, window in days, age)."""
    con = connect_local(*house.paths, extension_dir=EXT)
    try:
        con.execute("DELETE FROM lake.catalog.analysis_run")
        for kind, window, age in runs:
            con.execute(
                "INSERT INTO lake.catalog.analysis_run (finding_type, window_days, run_at) "
                "VALUES (?, ?, ?)",
                [kind, window, house.now - age],
            )
    finally:
        con.close()
    return house


class Ages:
    """Stands for Freshness: fixed parts, and who asked for them."""

    def __init__(self, parts: dict[str, Part] | None) -> None:
        self.answer = parts
        self.asked: list[Any] = []

    def peek(self, who: Any) -> dict[str, Part] | None:
        self.asked.append(who)
        return self.answer

    def parts(self, who: Any) -> dict[str, Part]:
        return self.peek(who) or {}


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


def local_app(data: Any, fresh: Any = None) -> AdminApp:
    """Everyone is an admin (auth_mode none, development only)."""
    app = AdminApp(
        AdminSettings(auth_mode="none", base_url=BASE), data=data, audit=MemoryAuditSink()
    )
    if fresh is not None:
        app.__dict__["freshness"] = fresh  # the cached property
    return app


@pytest.fixture
def stale_everywhere(monkeypatch: pytest.MonkeyPatch) -> Ages:
    """Every AdminApp sees data that are out of date in every part."""
    now = datetime.now(UTC)
    ages_ = Ages({name: Part("stale", now - 20 * D) for name in OLD})
    monkeypatch.setattr(AdminApp, "freshness", ages_)
    return ages_


# ---- who sees the banner ------------------------------------------------------------


async def test_a_reader_never_sees_the_banner_nor_starts_a_read(stale_everywhere: Ages) -> None:
    """Pages every role may open, a refused page and an unknown one."""
    entra = FakeEntra()
    entra.roles = [READER]
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        await sign_in(client, entra)
        for path in (*SMALL_PAGES, "/admin/audit", "/admin/diagnostics", "/admin/nothing"):
            resp = await client.get(path)
            assert BANNER not in resp.text, path
            assert not any(cause in resp.text for cause in STALE_CAUSES.values()), path
            assert "banner" not in resp.text, path
    assert stale_everywhere.asked == []


async def test_nobody_signed_in_sees_no_banner(stale_everywhere: Ages) -> None:
    entra = FakeEntra()
    entra.roles = []  # known to Entra ID, without a role here
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        for path in ("/admin/", "/admin/login", "/admin/auth/check", "/admin/tokens"):
            assert BANNER not in (await client.get(path)).text, path
        refused = await sign_in(client, entra)
        assert refused.status_code == 403
        assert BANNER not in refused.text
    assert stale_everywhere.asked == []


async def test_the_banner_of_an_admin_does_not_reach_a_reader(stale_everywhere: Ages) -> None:
    """The banner travels in a context variable: requests of two users at once and in
    turn, in one process and in one task."""
    boss, reader = FakeEntra(), FakeEntra()
    reader.roles = [READER]
    async with (
        client_for(make_app(boss, None, MemoryAuditSink())) as a,
        client_for(make_app(reader, None, MemoryAuditSink())) as r,
    ):
        await sign_in(a, boss)
        await sign_in(r, reader)
        for _ in range(3):
            assert BANNER in (await a.get("/admin/tokens")).text
            assert BANNER not in (await r.get("/admin/tokens")).text
        both = await asyncio.gather(
            *(c.get("/admin/tokens") for _ in range(10) for c in (a, r)),
        )
    for n, resp in enumerate(both):
        assert (BANNER in resp.text) == (n % 2 == 0)


# ---- what the pages say -------------------------------------------------------------


async def test_the_banner_is_fixed_text_in_every_language(stale_everywhere: Ages) -> None:
    async with client_for(local_app(None).build()) as client:
        for lang in ("en", "cs", "de", "nl", "pl"):
            text = (await client.get("/admin/tokens", headers={"accept-language": lang})).text
            (banner,) = re.findall(r'<p class="bad banner">.*?</p>', text, re.DOTALL)
            assert not re.search(r"\d", re.sub(r"<[^>]+>", "", banner)), lang  # no time
            links = re.findall(r'href="([^"]+)"', banner)
            assert len(links) == 1, lang
            assert links[0].startswith("https://github.com/xomtra/xomtra/"), lang
            if lang != "en":
                assert BANNER not in banner, lang  # translated
                assert not any(c in banner for c in STALE_CAUSES.values()), lang


async def test_cards_carry_no_text_of_the_house(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Names and states of the house are an instruction here; the cards and the banner
    are built from fixed texts and times only."""
    monkeypatch.setattr("xomtra_mcp.admin.status.lake_overview", lambda _: {})
    house = build(tmp_path, "old", ages(OLD, OLD))
    with house.open() as data:
        app = local_app(data)
        assert app.freshness is not None
        app.freshness.parts(ALL_VIEWS)
        async with client_for(app.build()) as client:
            text = (await client.get("/admin/")).text
    (banner,) = re.findall(r'<p class="bad banner">.*?</p>', text, re.DOTALL)
    assert all(cause in banner for cause in STALE_CAUSES.values())
    (cards,) = re.findall(r'<div class="cards">.*?</div></div></div>', text, re.DOTALL)
    for part in (banner, cards):
        for word in (INJECTION, VISIBLE, HIDDEN):
            assert word not in part
    for label in CARDS:
        assert f'>{label}</span></div><div class="v bad">' in cards


class Broken:
    """A lake that cannot be read; its error names a path."""

    timezone = "UTC"

    def __init__(self, error: type[Exception]) -> None:
        self.error = error

    def role_cursor(self, _: Any) -> Any:
        raise self.error(f"cannot open {SECRET}: {INJECTION}")

    @contextmanager
    def trusted_cursor(self) -> Iterator[Any]:
        raise duckdb.IOException(f"cannot open {SECRET}: {INJECTION}")
        yield


@pytest.mark.parametrize("error", [duckdb.IOException, RuntimeError, OSError, MemoryError])
async def test_a_broken_lake_fails_no_page_and_says_nothing(error: type[Exception]) -> None:
    app = local_app(Broken(error))
    async with client_for(app.build()) as client:
        for _ in range(3):  # before, during and after the first read
            for path in (*SMALL_PAGES, "/admin/audit"):
                resp = await client.get(path)
                assert resp.status_code == 200, path
                assert SECRET not in resp.text
                assert INJECTION not in resp.text
                assert BANNER not in resp.text  # not known is not out of date
            await asyncio.sleep(0.05)


async def test_a_broken_lake_reads_unknown_on_the_overview(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("xomtra_mcp.admin.status.lake_overview", lambda _: {})
    app = local_app(Broken(duckdb.IOException))

    async def nothing(*_: Any) -> Any:  # what else reads the lake is not asked here
        return "" if _ else None

    monkeypatch.setattr(app, "_findings", nothing)
    monkeypatch.setattr(app, "_run_limits", nothing)
    async with client_for(app.build()) as client:
        text = (await client.get("/admin/")).text
    for label in CARDS:
        assert f'>{label}</span></div><div class="v ">unknown</div>' in text
    assert SECRET not in text
    assert INJECTION not in text


async def test_pages_do_not_wait_for_a_blocked_lake() -> None:
    """Only one read hangs, however many pages are opened."""
    gate, started = threading.Event(), []

    class Blocked:
        timezone = "UTC"

        def role_cursor(self, _: Any) -> Any:
            started.append(1)
            gate.wait(20)
            raise duckdb.IOException("late")

    try:
        async with client_for(local_app(Blocked()).build()) as client:
            begun = time.monotonic()
            for _ in range(5):
                for path in SMALL_PAGES:
                    assert (await client.get(path)).status_code == 200
            assert time.monotonic() - begun < 2
        assert started == [1]
    finally:
        gate.set()


async def test_an_old_visit_makes_no_banner(tmp_path: Path) -> None:
    """What an admin saw 20 hours ago says nothing of the data now: no false banner on
    the first page, and the page after the new read is right (N403-3)."""
    was = build(tmp_path, "was", ages(*[dict.fromkeys(OLD, 20 * H + 20 * M)] * 2))
    now = build(tmp_path, "now", ages(NEW, NEW))

    class Lake:
        source: Any = None

        def role_cursor(self, who: Any) -> Any:
            return self.source.role_cursor(who)

    lake, clock = Lake(), {"now": was.now - 20 * H}
    with was.open() as old, now.open() as new:
        lake.source = old
        fresh = Freshness(lake, clock=lambda: clock["now"])
        assert {p.status for p in fresh.parts(ALL_VIEWS).values()} == {"ok"}
        for key, (until, parts) in fresh._cache.items():
            fresh._cache[key] = (until - 20 * 3600, parts)
        lake.source, clock["now"] = new, now.now
        async with client_for(local_app(new, fresh).build()) as client:
            assert BANNER not in (await client.get("/admin/tokens")).text
            assert {p.status for p in fresh.parts(ALL_VIEWS).values()} == {"ok"}
            assert BANNER not in (await client.get("/admin/tokens")).text


async def test_the_overview_reads_only_the_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR 135 point 4, also while the read of the ages hangs (N403-4)."""
    monkeypatch.setattr("xomtra_mcp.admin.status.lake_overview", lambda _: {})

    class Cached(Ages):
        def parts(self, who: Any) -> dict[str, Part]:
            raise AssertionError("a page waits for the lake")

    app = local_app(None, Cached(None))
    async with client_for(app.build()) as client:
        resp = await client.get("/admin/")
    assert resp.status_code == 200
    for label in CARDS:
        assert f'>{label}</span></div><div class="v ">unknown</div>' in resp.text


# ---- the run records ----------------------------------------------------------------


@pytest.fixture(scope="module")
def late_anomalies(tmp_path_factory: pytest.TempPathFactory) -> dict[str, House]:
    """Everything is new; the anomalies ran with the correlations or stopped 5 days ago."""
    base = tmp_path_factory.mktemp("runs")
    return {
        name: record(
            build(base, name, ages(NEW, NEW)), ("correlation", 365, H), ("anomaly", 28, age)
        )
        for name, age in (("both", H), ("late", 5 * D), ("very_late", 90 * D))
    }


@pytest.mark.parametrize("name", ["late", "very_late"])
def test_stopped_anomalies_are_told_only_with_the_findings(
    late_anomalies: dict[str, House], name: str
) -> None:
    """A role without the findings learns nothing of the run of the anomalies."""

    def told(house: House, who: Any) -> Any:
        with house.open() as data:
            return Freshness(data, clock=lambda: house.now).summary(who)

    both, late = late_anomalies["both"], late_anomalies[name]
    without = access(policy_with(["states", "statistics", "catalog_entity"]), "some")
    assert told(late, without) == told(both, without)
    assert "analysis" not in told(late, without)["parts"]
    for role in (ADMIN, READER):
        who = access(Policy.load(), role)
        assert told(both, who)["parts"]["analysis"]["status"] == "ok"
        assert told(late, who)["parts"]["analysis"]["status"] == "stale"


def test_get_brief_names_the_late_analysis_only_with_the_findings(
    late_anomalies: dict[str, House],
) -> None:
    def brief(name: str, who: Any) -> list[str]:
        with late_anomalies[name].open() as data:
            return list(data.get_brief(who, period="week")["sentences"])

    without = access(policy_with(["states", "statistics", "catalog_entity"]), "some")
    assert brief("late", without) == brief("both", without)
    who = access(Policy.load(), READER)
    assert brief("late", who) != brief("both", who)


@pytest.mark.parametrize("missing", ["correlation", "anomaly"])
def test_a_part_that_never_ran_is_said_only_with_the_findings(tmp_path: Path, missing: str) -> None:
    ran = {"correlation": "anomaly", "anomaly": "correlation"}[missing]
    house = record(build(tmp_path, "x", ages(NEW, NEW)), (ran, 28, H))
    without = access(policy_with(["states", "statistics", "catalog_entity"]), "some")
    with house.open() as data:
        fresh = Freshness(data)
        assert fresh.parts(access(Policy.load(), READER))["analysis"].status == "unknown"
        assert fresh.summary(without)["status"] == "ok"


def test_no_run_at_all_is_not_yet(tmp_path: Path) -> None:
    """The table exists from the installation on, before the first night."""
    house = record(build(tmp_path, "x", ages(NEW, NEW)))
    who = access(Policy.load(), READER)
    with house.open() as data:
        assert Freshness(data).parts(who)["analysis"].status == "not_yet"
        assert Freshness(data).field(who, ["analysis"]) is None


@pytest.mark.parametrize(
    ("runs", "status", "days"),
    [
        # A wrong clock in one window hides no real run of the part (N403-1).
        (
            (("correlation", 365, 3 * D), ("correlation", 30, -3 * D), ("anomaly", 28, H)),
            "stale",
            3,
        ),
        # A part known only from the future is a part without a run.
        ((("correlation", 365, -3 * D), ("anomaly", 28, H)), "unknown", None),
        ((("correlation", 365, -3 * D), ("anomaly", 28, 4 * D)), "stale", 4),
        ((("correlation", 365, -D), ("anomaly", 28, -D)), "unknown", None),
        # A known old run stays a warning although the other part never ran (N403-6).
        ((("correlation", 365, 5 * D),), "stale", 5),
        ((("anomaly", 28, 5 * D),), "stale", 5),
        ((("correlation", 365, 90 * D), ("anomaly", 28, H)), "stale", 90),
    ],
)
def test_no_clock_and_no_missing_part_silences_the_warning(
    tmp_path: Path, runs: tuple[Any, ...], status: str, days: int | None
) -> None:
    house = record(build(tmp_path, "x", ages(NEW, NEW)), *runs)
    who = access(Policy.load(), READER)
    with house.open() as data:
        assert Freshness(data).parts(who)["analysis"].status == status
        speech = data.get_brief(who, period="week")["speech"]
    if days is None:
        assert "The last analysis ran" not in speech
    else:
        assert f"The last analysis ran {days} days ago" in speech


def test_an_unreadable_run_record_is_unknown_and_fails_nothing(tmp_path: Path) -> None:
    """The type of the time is wrong: neither ok nor not_yet, and get_brief answers."""
    house = build(tmp_path, "x", ages(NEW, NEW))
    con = connect_local(*house.paths, extension_dir=EXT)
    try:
        con.execute("DROP TABLE lake.catalog.analysis_run")
        con.execute(
            "CREATE TABLE lake.catalog.analysis_run (finding_type VARCHAR, window_days INTEGER, "
            "run_at VARCHAR)"
        )
        con.execute(
            "INSERT INTO lake.catalog.analysis_run VALUES ('correlation', 365, ?)", [INJECTION]
        )
    finally:
        con.close()
    who = access(Policy.load(), READER)
    with house.open() as data:
        said = Freshness(data).summary(who)
        assert said["parts"]["analysis"] == {"status": "unknown"}
        assert said["parts"]["states"]["status"] == "ok"
        assert INJECTION not in json.dumps(said)
        assert data.get_brief(who, period="week")["sentences"]


@pytest.mark.parametrize("sql", ["DROP TABLE lake.catalog.analysis_run", "ALTER"])
def test_a_lake_from_before_the_run_record_is_not_yet(tmp_path: Path, sql: str) -> None:
    house = build(tmp_path, "x", ages(NEW, NEW))
    con = connect_local(*house.paths, extension_dir=EXT)
    try:
        con.execute("DROP TABLE lake.catalog.analysis_run")
        if sql == "ALTER":  # a record without the part
            con.execute("CREATE TABLE lake.catalog.analysis_run (run_at TIMESTAMPTZ)")
            con.execute("INSERT INTO lake.catalog.analysis_run VALUES (now())")
    finally:
        con.close()
    who = access(Policy.load(), READER)
    with house.open() as data:
        assert Freshness(data).parts(who)["analysis"].status == "not_yet"
        assert data.get_brief(who, period="week")["sentences"]


def test_the_anomaly_record_is_no_run_of_the_correlations(tmp_path: Path) -> None:
    """The new row carries a longer window than every correlation and empty columns; what
    describes the correlations must not change (get_findings, admin limits and trust)."""

    def read(house: House) -> Any:
        with house.open() as data:
            who = access(Policy.load(), ADMIN)
            return (
                analysis.run_confidence(data),
                analysis.run_limits(data, now=house.now),
                {k: v for k, v in data.get_findings(who).items() if k != "findings"},
            )

    house = build(tmp_path, "x", ages(NEW, NEW))
    before = read(house)
    con = connect_local(*house.paths, extension_dir=EXT)
    try:
        correlations.record_done(con, finding_type="anomaly", window_days=9999, now=house.now)
        kept = con.execute(
            "SELECT finding_type, count(*) FROM lake.catalog.analysis_run GROUP BY 1 ORDER BY 1"
        ).fetchall()
    finally:
        con.close()
    assert kept == [("anomaly", 1), ("correlation", 1)]  # the correlation stays
    assert read(house) == before
    assert before[0]
    assert before[1] is not None


@pytest.mark.parametrize("broken", [None, "load_grid", "write_findings"])
def test_only_a_finished_run_of_the_anomalies_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str | None
) -> None:
    """A run that fails on the way keeps the old time, so the warning stays; one that
    ends, also with too little data, is recorded at the time of the run."""

    def fail(*_: Any, **__: Any) -> Any:
        raise RuntimeError("no")

    house = record(build(tmp_path, "x", ages(NEW, NEW)), ("anomaly", 28, 3 * D))
    con = connect_local(*house.paths, extension_dir=EXT)
    try:
        if broken:
            monkeypatch.setattr(correlations, broken, fail)
            with pytest.raises(RuntimeError):
                anomalies.run(con, anomalies.AnomalyParams(), now=house.now)
        else:
            anomalies.run(con, anomalies.AnomalyParams(), now=house.now)
        assert con.execute(
            "SELECT finding_type, run_at FROM lake.catalog.analysis_run"
        ).fetchall() == [("anomaly", house.now - (3 * D if broken else 0 * D))]
    finally:
        con.close()


def test_a_failed_record_keeps_the_last_one(tmp_path: Path) -> None:
    """Deleting the old row and writing the new one is one step."""
    house = record(build(tmp_path, "x", ages(NEW, NEW)), ("anomaly", 28, 3 * D))
    con = connect_local(*house.paths, extension_dir=EXT)
    try:
        with pytest.raises(duckdb.Error):
            correlations.record_done(
                con,
                finding_type="anomaly",
                window_days="no number",  # type: ignore[arg-type]
                now=house.now,
            )
        assert con.execute("SELECT run_at FROM lake.catalog.analysis_run").fetchall() == [
            (house.now - 3 * D,)
        ]
    finally:
        con.close()


# ---- pins ---------------------------------------------------------------------------


def _callers(name: str) -> set[str]:
    found = set()
    for path in SOURCE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and name in {
                    getattr(call.func, "id", None),
                    getattr(call.func, "attr", None),
                }:
                    found.add(f"{path.name}:{node.name}")
    return found


def test_pin_who_reads_the_run_record_outside_the_views() -> None:
    """``run_record`` and ``run_times`` name a table of the lake, so every use of them is
    a read outside the views of the role: a new one needs a reason and a test here."""
    assert _callers("run_record") == {"freshness.py:run_times", "freshness.py:_analysis"}
    assert _callers("run_times") == {"freshness.py:_analysis", "data.py:_last_run_at"}
    names = set(re.findall(r"\b[a-z_]+\b", re.sub(r"'\w+'", "", freshness_mod.run_times())))
    assert names <= {"max", "run_at", "finding_type", "until"} | {
        "lake",
        "catalog",
        "analysis_run",
    }


def test_pin_who_asks_with_every_view() -> None:
    """``ALL_VIEWS`` reads the whole house: only the two places of the admin GUI, after
    the check of the role."""
    uses = [
        (path.name, line.strip())
        for path in SOURCE.rglob("*.py")
        for line in path.read_text("utf-8").splitlines()
        if "ALL_VIEWS" in line and not line.startswith("ALL_VIEWS")
    ]
    assert len(uses) == 2
    assert {name for name, _ in uses} == {"app.py"}
    assert all("self.freshness.p" in line for _, line in uses)


def test_the_required_parts_are_those_the_age_reads() -> None:
    """A part recorded but not read, or read but never recorded, is not watched."""
    named = re.findall(r"IN \((.*?)\)", freshness_mod.run_times())
    assert [tuple(re.findall(r"'(\w+)'", n)) for n in named] == [correlations.REQUIRED_RUNS]
    assert freshness_mod.REQUIRED_RUNS == correlations.REQUIRED_RUNS
