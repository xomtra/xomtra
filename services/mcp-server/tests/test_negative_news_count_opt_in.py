"""Independent negative tests of ADR 134 point 7A (PR #332): the count mark is opt-in.

Written by a session other than the author of PR #332 (ADR 104 point 3), from ADR 134
point 7A (ADR 075 variant B) and the diff. The cases go end to end: the real audit
migrations (fresh and an upgrade across 0018), the real schema ``news`` as the admin
role, the real admin app (card News, session, CSRF) and the real news job against the
local HTTPS server for ``news.xomtra.com``; only the wire tells whether the mark
``X-Xomtra-Count`` left. The helpers come from the earlier independent negative tests of
the news channel (``test_admin_news_card_negative.py`` and through it PR 1b); no helper
or fixture of the author of #332 is used.

Requirements under test:

* a new installation and an upgraded one without the administrator's own choice never
  send the mark, also when the configuration allows it (``XOMTRA_NEWS_COUNT=true`` or
  unset only allows);
* saving the card without ticking the box (e.g. to change the news switch) never turns
  the count on;
* only the administrator's tick turns it on, the change is audited first, and an upgrade
  or a later start leaves that choice alone;
* the news themselves keep coming in every case (the channel stays on by default).

The Postgres cases need ``XOMTRA_TEST_PG_DSN`` (a superuser); CI sets it.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from hacore import migrations as mig
from hacore.news.store import PostgresNewsStore, Switches


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec
    assert spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# Helpers of the 2b negative tests (real app, admin role, job on the fake clock, wire).
cn = _load("_news_card_negative_332", Path(__file__).with_name("test_admin_news_card_negative.py"))
nn, nf = cn.nn, cn.nf
net = cn.net  # fixture: local HTTPS server for news.xomtra.com behind a CONNECT proxy
pg = cn.pg  # fixture: a fresh database with every audit migration
postgres = cn.postgres
# "Check now" (the other path to a request) through the real app and job.
cc = _load(
    "_news_check_now_negative_332",
    Path(__file__).with_name("test_admin_news_check_now_negative.py"),
)
UPGRADE = "xomtra:upgrade 0018 (ADR 134)"
OPT_IN = 18  # the migration that makes the count opt-in


def store_of(connect: Callable[[], Any]) -> PostgresNewsStore:
    return PostgresNewsStore(cn.admin_connect(connect))


def count_box(page: str) -> str:
    """The <input> of the count box on the card."""
    start = page.index("name=news_count")
    return page[page.rindex("<input", 0, start) : page.index(">", start)]


def wire(store: PostgresNewsStore, net_: Any, monkeypatch: pytest.MonkeyPatch, **kw: Any) -> Any:
    """Three days of the job as the admin app builds it; (feed requests, marks)."""
    cn.run_job_days(store, net_, monkeypatch, days=3, **kw)
    return len(nn.feed_requests(net_)), cn.marks(net_)


@pytest.fixture
def before_0018() -> Iterator[tuple[Callable[[], Any], str]]:
    """A database migrated up to 0017 (the release before #332)."""
    psycopg2 = pytest.importorskip("psycopg2")
    assert nf.DSN
    name = f"neg332_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(nf.DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in nf.ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
        cur.execute(f"GRANT CREATE ON DATABASE {name} TO neg_ops")

    def connect() -> Any:
        return psycopg2.connect(nf.DSN, dbname=name)

    full = mig.load("audit")
    assert [m.version for m in full.migrations][OPT_IN - 1] == OPT_IN
    old = mig.Component("audit", full.migrations[: OPT_IN - 1], full.repeatable)
    with closing(connect()) as conn:
        mig.migrate(conn, old, nf._params(name), nf._quote, version="old")
    try:
        yield connect, name
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def upgrade(connect: Callable[[], Any], name: str) -> list[str]:
    with closing(connect()) as conn:
        done: list[str] = mig.migrate(
            conn, mig.load("audit"), nf._params(name), nf._quote, version="new"
        )
    return done


def old_row(connect: Callable[[], Any], news: bool, count: bool, by: str = "u-admin") -> None:
    """What the card of the release before #332 stored (the box ticked by default)."""
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO news.setting (id, news, news_count, changed_by) VALUES (1, %s, %s, %s)",
            (news, count, by),
        )


# --- 1. a new installation -----------------------------------------------------------------


@postgres
@pytest.mark.parametrize("configured", [True])  # the default of compose and the add-on
def test_a_new_installation_sends_no_mark(
    pg: Any, net: Any, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    connect, _ = pg
    store = store_of(connect)
    assert cn.setting_row(connect) == []
    feeds, marks = wire(store, net, monkeypatch, count_enabled=configured)
    assert feeds >= 3  # the news keep coming
    assert marks == []


@postgres
def test_a_new_installation_shows_the_box_unticked(pg: Any) -> None:
    connect, _ = pg
    app, asgi, _ = cn.make_app(store_of(connect))
    page = cn.request(app, asgi, "u-admin", "GET", "/admin/").text
    box = count_box(page)
    assert "checked" not in box
    assert "disabled" not in box  # the configuration allows it; it is just off
    assert "X-Xomtra-Count" not in page  # the shown request has no mark


@postgres
@pytest.mark.parametrize(
    "form",
    [
        {"news": "1"},  # the news switch saved alone
        {"news": "1", "news_count": ""},
        {"news": "1", "news_count": "0"},
        {"news": "1", "news_count": "on"},  # not the box's value
        {"news": "1", "news_count": "true"},
    ],
)
def test_saving_the_card_without_the_tick_never_turns_the_count_on(
    pg: Any, net: Any, monkeypatch: pytest.MonkeyPatch, form: dict[str, str]
) -> None:
    connect, _ = pg
    store = store_of(connect)
    app, asgi, _ = cn.make_app(store)
    resp = cn.request(app, asgi, "u-admin", "POST", "/admin/news", data=form)
    assert resp.status_code == 303
    assert cn.setting_row(connect)[0][:2] == (True, False)
    feeds, marks = wire(store, net, monkeypatch)
    assert feeds >= 3
    assert marks == []


@postgres
def test_a_row_written_without_the_count_is_off(pg: Any) -> None:
    # Any writer of the table that names only the news switch gets the default: off.
    connect, _ = pg
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(f"SET ROLE {cn.ADMIN_ROLE}")
        cur.execute("INSERT INTO news.setting (id, news, changed_by) VALUES (1, true, 'x')")
    assert store_of(connect).switches() == Switches(news=True, news_count=False)


@postgres
def test_check_now_on_a_new_installation_sends_no_mark(
    pg: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect, _ = pg
    app, asgi, _, job = cc.with_job(store_of(connect), monkeypatch)  # configuration allows
    assert job is not None
    cc.press(app, asgi)
    cc.press(app, asgi)
    assert len(cc.feed_requests(net)) == 2
    assert cc.marks(net) == []


# --- 2. the administrator's own choice -----------------------------------------------------


@postgres
def test_only_the_tick_turns_the_count_on_and_it_is_audited_first(
    pg: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect, _ = pg
    store = store_of(connect)
    seen: list[Any] = []

    def before_write(record: Any) -> None:
        seen.append(store.switches())  # the state when the record is written

    app, asgi, sink = cn.make_app(store, audit=cn.Sink(on_write=before_write))
    form = {"news": "1", "news_count": "1"}
    assert cn.request(app, asgi, "u-admin", "POST", "/admin/news", data=form).status_code == 303
    records = [r for r in sink.records if r.tool == "admin:news_setting"]
    assert [r.arguments for r in records] == [{"news": True, "news_count": True}]
    assert seen[-1].news_count is False  # recorded before it took effect
    feeds, marks = wire(store, net, monkeypatch)
    assert feeds >= 3
    assert 1 <= len(marks) <= feeds  # control: the mark does leave


@postgres
def test_a_reader_cannot_turn_the_count_on(pg: Any) -> None:
    connect, _ = pg
    app, asgi, sink = cn.make_app(store_of(connect))
    form = {"news": "1", "news_count": "1"}
    resp = cn.request(app, asgi, "u-reader", "POST", "/admin/news", data=form)
    assert resp.status_code == 403
    assert cn.setting_row(connect) == []
    tried = [r for r in sink.records if r.tool == "admin:news_setting"]
    assert {r.outcome for r in tried} == {"denied"}


@postgres
def test_the_configuration_false_beats_the_tick(
    pg: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect, _ = pg
    store = store_of(connect)
    store.set_switches(Switches(news=True, news_count=True), "u-admin")
    feeds, marks = wire(store, net, monkeypatch, count_enabled=False)
    assert feeds >= 3
    assert marks == []


# --- 3. an upgrade across 0018 -------------------------------------------------------------


@postgres
@pytest.mark.parametrize(
    "row",
    [
        None,  # never saved: the old default was on
        (True, True, "u-admin"),  # saved with the box ticked by default
        (True, True, "xomtra:install"),
    ],
)
def test_after_the_upgrade_no_mark_leaves_without_a_new_choice(
    before_0018: Any, net: Any, monkeypatch: pytest.MonkeyPatch, row: Any
) -> None:
    connect, name = before_0018
    if row is not None:
        old_row(connect, *row)
    assert "0018_news_count_opt_in" in upgrade(connect, name)
    store = store_of(connect)
    assert store.switches().news_count is False
    app, asgi, _ = cn.make_app(store)
    assert "checked" not in count_box(cn.request(app, asgi, "u-admin", "GET", "/admin/").text)
    feeds, marks = wire(store, net, monkeypatch)
    assert feeds >= 3  # the news stay on
    assert marks == []


@postgres
def test_check_now_after_the_upgrade_sends_no_mark(
    before_0018: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect, name = before_0018
    old_row(connect, True, True)
    upgrade(connect, name)
    app, asgi, _, _ = cc.with_job(store_of(connect), monkeypatch)
    cc.press(app, asgi)
    assert len(cc.feed_requests(net)) == 1
    assert cc.marks(net) == []


@postgres
def test_the_upgrade_keeps_news_off_where_they_were_off(before_0018: Any) -> None:
    connect, name = before_0018
    old_row(connect, False, True)
    upgrade(connect, name)
    assert store_of(connect).switches() == Switches(news=False, news_count=False)


@postgres
def test_the_upgrade_is_in_the_audit_log_with_what_it_replaced(before_0018: Any) -> None:
    connect, name = before_0018
    old_row(connect, True, True, "ann")
    upgrade(connect, name)
    rows = cn.rows(
        connect,
        "SELECT username, tool, arguments->>'news_count', arguments->'before'->>'news_count', "
        "arguments->'before'->>'changed_by' FROM audit.tool_call "
        "WHERE tool = 'admin:news_setting'",
    )
    assert rows == [("xomtra:upgrade", "admin:news_setting", "false", "true", "ann")]
    assert cn.setting_row(connect) == [(True, False, UPGRADE)]


@postgres
def test_a_choice_made_after_the_upgrade_survives_later_starts(
    before_0018: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect, name = before_0018
    old_row(connect, True, True)
    upgrade(connect, name)
    store = store_of(connect)
    app, asgi, _ = cn.make_app(store)
    form = {"news": "1", "news_count": "1"}
    assert cn.request(app, asgi, "u-admin", "POST", "/admin/news", data=form).status_code == 303
    for _ in range(2):  # every start runs the migrations again
        assert upgrade(connect, name) == []
    assert cn.setting_row(connect)[0][:2] == (True, True)
    _, marks = wire(store, net, monkeypatch)
    assert marks
