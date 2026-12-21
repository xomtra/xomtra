"""Independent negative tests of the card News and the admin switches (ADR 075 v2.1
part 2b, §5 to §7 and §10).

Written by a different session than the code (ADR 104), from ADR 075 and the public API
of the PR: ``AdminApp`` (Overview, ``POST /admin/news``, ``start_news``),
``xomtra_mcp.admin.news_card.render_text``, ``xomtra_mcp.admin.news.build_job`` and
``hacore.news.store.PostgresNewsStore`` with the migration ``audit/*_news_setting.sql``.

The tests go through the real admin app (session sign-in, role gate, CSRF headers), the
real Postgres schema ``news`` as the admin role, the real job and the real
``hacore.news.attempt`` against the local HTTPS server for ``news.xomtra.com`` of the
earlier negative tests (``test_admin_news_negative.py``, PR 1b helpers). The Postgres
tests need ``XOMTRA_TEST_PG_DSN`` (a superuser); CI sets it.

A test marked ``xfail(strict=True)`` is a finding: it fails today and must start passing
once the code is fixed (then the marker goes).
"""

from __future__ import annotations

import ast
import asyncio
import html as html_mod
import importlib.util
import random
import re
import sys
import time
from collections.abc import Callable
from contextlib import closing
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx2
import pytest
from pydantic import SecretStr

from hacore.news.store import PostgresNewsStore, Switches
from xomtra_mcp import __version__
from xomtra_mcp.access import READER, MemoryAccessStore
from xomtra_mcp.admin import news as job_mod
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.news_card import render_text
from xomtra_mcp.audit import AuditError, AuditRecord
from xomtra_mcp.tokens import MemoryTokenStore

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "services/mcp-server/src/xomtra_mcp"


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec
    assert spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# The helpers of the 2a negative tests (Clock, Audit, job, net, doc) and through them of
# PR 1b (nf: HTTPS server behind a CONNECT proxy, throwaway signing keys, Postgres).
nn = _load("_news_negative_2a", Path(__file__).with_name("test_admin_news_negative.py"))
nf = nn.nf
Clock, Stop, START = nn.Clock, nn.Stop, nn.START
net = nn.net  # fixture
pg = nf.pg  # fixture: a fresh database with all audit migrations
ADMIN_ROLE = nf.ROLES["audit_admin_user"]
BASE = "https://xomtra.example.org"
SAME_ORIGIN = {"sec-fetch-site": "same-origin"}
MARK = "x-xomtra-count"


# --- an oracle for links, written from ADR 075 §5, independent of the PR's regex ------

HOSTS = {"xomtra.com", "www.home-assistant.io", "github.com"}


def allowed_href(href: str) -> bool:
    """https, one of the three hosts (github.com only under /xomtra), no userinfo, port,
    query, percent-encoding, backslash, dot segments or non-ASCII."""
    if not href.isascii() or any(c in href for c in "%\\@?'\"<> \t\r\n"):
        return False
    parts = urlsplit(href)
    if parts.scheme != "https" or parts.netloc not in HOSTS or parts.query:
        return False
    segments = parts.path.split("/")[1:]
    if any(s in {".", ".."} or s.startswith(".") for s in segments):
        return False
    if "" in segments[:-1]:  # "//" inside the path
        return False
    return parts.netloc != "github.com" or (len(segments) >= 1 and segments[0] == "xomtra")


class Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def parse(html: str) -> Tags:
    p = Tags()
    p.feed(html)
    p.close()
    return p


FORMAT = {"strong", "code", "ul", "ol", "li", "h4", "h5", "pre"}  # ADR 128, no attributes


def assert_safe(text: str) -> list[str]:
    """Only <a> with exactly the three attributes and an allowed href, and the formatting
    tags of ADR 128 without any attribute; the visible text is the input unchanged when
    nothing is formatted, else a subsequence of it (nothing added). Returns the hrefs."""
    out = render_text(text)
    p = parse(out)
    hrefs = []
    formatted = False
    for tag, attrs in p.tags:
        if tag in FORMAT:
            assert not attrs, (text, out)
            formatted = True
            continue
        assert tag == "a", (text, out)
        assert attrs.keys() == {"href", "target", "rel"}, (text, out)
        assert attrs["target"] == "_blank"
        assert attrs["rel"] == "noopener noreferrer nofollow"
        href = attrs["href"] or ""
        assert allowed_href(href), (text, href)
        hrefs.append(href)
    shown = "".join(p.text)
    if not formatted and "](" not in text:
        assert shown == text, (text, out)
    else:  # only the marks of ADR 128 may go, never other text, and nothing is added
        assert _marks_off(shown) == _marks_off(text), (text, out)
    return hrefs


def _marks_off(text: str) -> str:
    """Without list and heading marks at a line start, emphasis and code marks and line
    breaks (lists and headings end their line with a tag): what must stay of a text
    whatever the formatting did. Spaces and every other character are compared."""
    text = re.sub(r"(?m)^```[A-Za-z0-9_-]*$", "", text)  # fence lines with a language
    text = re.sub(r"(?m)^(?:[-*]|\d{1,3}\.|#{3,4}) +", "", text)
    return re.sub(r"\*\*|`|\n", "", text)  # only the marks of ADR 128 (no italic)


# --- 1. Rendering: XSS and getting round the link allowlist (§5) ---------------------

NOT_LINKS = [
    # userinfo, ports, other hosts that start or end like an allowed one
    "https://user@xomtra.com/",
    "https://xomtra.com:443/",
    "https://xomtra.com:@evil.example/",
    "https://www.home-assistant.io.evil.example/",
    "https://www.home-assistant.io@evil.example/",
    "https://github.com/xomtra.evil.example/",
    "https://github.com/xomtra@evil.example/",
    "https://github.com/xomtra:x@evil.example/",
    "https://github.com.evil.example/xomtra/",
    "https://github.com/xomtra-evil/repo",
    "https://github.com/xomtrax",
    "https://github.com/",
    "https://github.com/Xomtra/x",
    "https://evil.example#https://xomtra.com/",
    # scheme and authority tricks
    "//xomtra.com/",
    "//evil.example/",
    "https:/xomtra.com/",
    "https:xomtra.com/",
    "https:///evil.example/",
    "https:\\\\evil.example/",
    "https://xomtra.com\\@evil.example/",
    "javascript://xomtra.com/%0aalert(1)",
    "ftp://xomtra.com/",
    "Https://xomtra.com/",
    # encodings
    "https://%78omtra.com/",
    "https://xomtra%2ecom/",
    "https://xomtra.com%2F@evil.example/",
    "https://xomtra.com/%2e%2e/%2e%2e/evil",
    "https://xomtra.com/a%0d%0aSet-Cookie:x",
    "https://xomtra.com/&#x2e;&#x2e;/evil",
    "https://xomtra.com/&quot;onmouseover=alert(1)",
    "https://xomtra.com/?redirect=https://evil.example",
    "https://xomtra.com/a;b=c",
    # unicode and IDN look-alikes
    "https://xomtra\u3002com/",  # ideographic full stop, a dot for IDNA
    "https://xomtra\uff0ecom/",  # fullwidth full stop
    "https://xomtra.com\u2044evil.example/",  # fraction slash
    "https://xomtra.com\u2215evil.example/",  # division slash
    "https://xn--xomtra-9ya.com/",
    "https://xomtr\u0430.com/",  # Cyrillic a
    "https://xomtra.com\u200b.evil.example/",  # zero width space
    "https://xomtra.com/\u202egnp.exe",  # right-to-left override in the path
    "https://www.home-assistant.io\u00ad/",  # soft hyphen
    "\uff48ttps://xomtra.com/",  # fullwidth h: not a link, and no partial link either
    "https://github.com/xomtra\u2024evil",
    # dot segments in every position
    "https://github.com/xomtra/../../evil/x",
    "https://github.com/xomtra/./../evil",
    "https://www.home-assistant.io/.well-known/x",
]

XSS = [
    "<script>alert(1)</script>",
    "<scr<script>ipt>alert(1)</script>",
    '<a href="https://xomtra.com/">x</a>',
    "<a href=https://xomtra.com/ onclick=alert(1)>x</a>",
    'https://xomtra.com/"><script>alert(1)</script>',
    "https://xomtra.com/'><svg onload=alert(1)>",
    "https://xomtra.com/`onmouseover=alert(1)`",
    "https://xomtra.com/</div><script>alert(1)</script>",
    "<img src=https://xomtra.com/pixel.png>",
    "![x](https://xomtra.com/pixel.png)",
    "<meta http-equiv=refresh content='0;url=https://evil.example/'>",
    "<form action=https://evil.example/><button>OK</button></form>",
    "<base href=https://evil.example/>",
    "<!--",
    "]]><![CDATA[<script>alert(1)</script>",
    "&lt;script&gt;alert(1)&lt;/script&gt;",
    "&#60;script&#62;",
    "\x3cscript\x3e",
    "<\u017fcript>",  # long s, upper-cases to S
    "<style>@import 'https://evil.example/x.css'</style>",
    "[ok](https://xomtra.com/) [bad](https://evil.example/)",
    "https://xomtra.com/\nhttps://evil.example/",
]


@pytest.mark.parametrize("text", NOT_LINKS)
def test_lookalike_or_foreign_addresses_never_become_links(text: str) -> None:
    hrefs = assert_safe(text)
    # One rule: a link candidate runs from "https://" to the next space or delimiter
    # (quote, bracket, angle bracket...) and becomes a link only if all of it matches.
    # Here every candidate starts at the start of the text, so nothing is linked; an
    # allowed address that starts its own candidate later in a text is linked (below).
    assert hrefs == [], (text, hrefs)


@pytest.mark.parametrize("text", XSS)
def test_hostile_markup_stays_text(text: str) -> None:
    assert_safe(text)


@pytest.mark.parametrize(
    ("text", "href"),
    [
        # an allowed address inside other text is linked as that address only
        ("data:text/html,https://xomtra.com/", "https://xomtra.com/"),
        ("javascript:https://xomtra.com/x", "https://xomtra.com/x"),
        # trailing dots end a sentence, they never become a dot segment
        ("https://github.com/xomtra/..", "https://github.com/xomtra/"),
        ("https://xomtra.com/a/...", "https://xomtra.com/a/"),
    ],
)
def test_an_allowed_address_inside_other_text_links_only_itself(text: str, href: str) -> None:
    assert assert_safe(text) == [href]


def test_only_the_allowed_one_of_two_links_becomes_a_link() -> None:
    assert assert_safe("[ok](https://xomtra.com/) [bad](https://evil.example/)") == [
        "https://xomtra.com/"
    ]


FRAGMENTS = [
    "https://",
    "http://",
    "//",
    "xomtra.com",
    "www.home-assistant.io",
    "github.com",
    "/xomtra",
    "/",
    "..",
    ".",
    "%2e",
    "%",
    "@",
    ":",
    "443",
    "?",
    "#",
    "a",
    "-",
    "_",
    "~",
    "evil.example",
    "<",
    ">",
    '"',
    "'",
    "`",
    "&",
    ";",
    "=",
    "(",
    ")",
    "[",
    "]",
    " ",
    "\n",
    "\t",
    "\\",
    "\u3002",
    "\u200b",
    "\u202e",
    "\u0430",
    "\uff0e",
    "javascript:",
    "<a href=",
    "<script>",
    "</a>",
    "&#x3c;",
    "\u00a0",
]


def test_random_mixtures_never_break_out_of_the_allowlist() -> None:
    """3000 random mixtures of the pieces above: every link passes the independent
    oracle and the visible text is exactly the input."""
    rng = random.Random(2026_12_01)  # noqa: S311 - reproducible
    for _ in range(3000):
        text = "".join(rng.choice(FRAGMENTS) for _ in range(rng.randint(1, 14)))
        assert_safe(text)


@pytest.mark.parametrize(
    "text",
    [
        "https://" * 20_000,
        "https://xomtra.com" + "/a" * 50_000,
        "https://xomtra.com/" + "a" * 4000 + "!" * 50_000,
        "https://github.com/xomtra" + "/." * 50_000,
        ("https://xomtra.com/" + "x" * 99 + "/") * 2000,
    ],
)
def test_long_hostile_bodies_render_fast(text: str) -> None:
    """No catastrophic backtracking (the body is limited to 4000 characters by the file
    rules; the renderer must still not be the weak point)."""
    t0 = time.perf_counter()
    assert_safe(text)
    assert time.perf_counter() - t0 < 2.0


# --- helpers: the real admin app, the real schema news as the admin role -------------


def admin_connect(connect: Callable[[], Any]) -> Callable[[], Any]:
    """A connection of the admin role (what XOMTRA_AUDIT_ADMIN_USER gets), not superuser."""

    def c() -> Any:
        conn = connect()
        with conn.cursor() as cur:
            cur.execute(f"SET ROLE {ADMIN_ROLE}")
        conn.commit()
        return conn

    return c


def rows(connect: Callable[[], Any], sql: str, args: tuple[Any, ...] = ()) -> list[Any]:
    out: list[Any] = nf._rows(connect, sql, args)
    return out


class Sink:
    """The audit sink; ``on_write`` sees each record before it is kept."""

    def __init__(
        self, *, fail: Callable[[AuditRecord], bool] | None = None, on_write: Any = None
    ) -> None:
        self.records: list[AuditRecord] = []
        self.fail = fail
        self.on_write = on_write

    async def write(self, record: AuditRecord) -> None:
        if self.fail is not None and self.fail(record):
            raise AuditError("audit database unavailable")
        if self.on_write is not None:
            self.on_write(record)
        self.records.append(record)

    def tools(self) -> list[str]:
        return [r.tool for r in self.records]


def make_app(
    store: Any, *, news: bool = True, news_count: bool = True, audit: Sink | None = None
) -> tuple[AdminApp, Any, Sink]:
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("n" * 40),
        news=news,
        news_count=news_count,
    )
    access = MemoryAccessStore()
    access.ha_user_seen("u-admin", "u-admin", True)
    access.ha_user_seen("u-reader", "u-reader", False)
    access.set_ha_user_role("u-reader", READER, "test")
    sink = audit or Sink()
    app = AdminApp(
        settings,
        data=None,
        audit=sink,
        tokens=MemoryTokenStore(),
        access=access,
        news_store=store,
    )
    app.news.clock = lambda: START + timedelta(hours=2)  # the fake time of the files
    return app, app.build(), sink


async def call(
    app: AdminApp, asgi: Any, user: str, method: str, path: str, **kw: Any
) -> httpx2.Response:
    cookie = await app.start_session({"idp": "ha", "sub": user, "username": user})
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=asgi), base_url=BASE, cookies={SESSION_COOKIE: cookie}
    ) as client:
        headers = {**SAME_ORIGIN, **kw.pop("headers", {})}
        return await client.request(method, path, headers=headers, **kw)


def request(app: AdminApp, asgi: Any, user: str, method: str, path: str, **kw: Any) -> Any:
    return asyncio.run(call(app, asgi, user, method, path, **kw))


def setting_row(connect: Callable[[], Any]) -> list[Any]:
    return rows(connect, "SELECT news, news_count, changed_by FROM news.setting")


def run_job_days(
    store: PostgresNewsStore,
    net_: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    count_enabled: bool = True,
    days: int = 3,
    on_sleep: Callable[[Any, int], None] | None = None,
    stop_at: int = 10_000,
) -> Any:
    """The job as ``build_job`` makes it (``switches=store.switches``) on the real store,
    for ``days`` days of the fake clock; a fresh signed file is served every day."""
    monkeypatch.setattr(job_mod, "connector", lambda dsn: store._connect)
    audit = nn.Audit(stop_at=stop_at)
    fresh = nn.fresh(net_)
    end = START + timedelta(days=days)

    def sleeping(now: Any, i: int) -> None:
        fresh(now, i)
        if on_sleep is not None:
            on_sleep(now, i)
        if now > end:
            raise Stop

    clock = Clock(on_sleep=sleeping)
    job = job_mod.build_job(
        "postgresql://unused",
        audit,
        enabled=True,
        count_enabled=count_enabled,
        version=__version__,  # as the admin app passes them (the card shows the same)
        xomtra_edition="full",
    )
    assert job is not None
    job.clock, job.sleep, job.rng = clock, clock.sleep, random.Random(3)  # noqa: S311
    # due from the start: the stored state says the first attempt is overdue
    store.load(nn.due_state())
    with pytest.raises(Stop):
        asyncio.run(job.run())
    return audit


def marks(net_: Any) -> list[str]:
    return [s.path for s in net_.seen if any(k.lower() == MARK for k, _ in s.headers)]


@pytest.fixture
def db(pg: tuple[Any, str]) -> tuple[Callable[[], Any], PostgresNewsStore]:
    connect, _ = pg
    store = PostgresNewsStore(admin_connect(connect))
    # An administrator ticked both boxes: the count is opt-in since ADR 134 point 7A, and
    # these tests attack what happens to the mark once it is on.
    store.set_switches(Switches(news=True, news_count=True), "u-admin")
    return connect, store


needs_pg = pytest.mark.postgres, nf.needs_pg


def postgres(f: Any) -> Any:
    for mark in reversed(needs_pg):
        f = mark(f)
    return f


# --- 2. The card through the real app: a hostile signed file (§5, T4) -----------------


@postgres
def test_a_hostile_signed_file_reaches_the_overview_only_as_text(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stolen key or an author's mistake (T4): the file is valid and stored by the real
    attempt; the Overview shows it as text, links only from the allowlist."""
    connect, store = db
    hostile = {
        "en": (
            "<script>alert('b')</script> https://xomtra.com/ok "
            "https://xomtra.com@evil.example/ [x](javascript:alert(1)) "
            '<img src=https://xomtra.com/p.png> https://github.com/xomtra/"onclick=alert(1)'
        ),
        "cs": "<iframe src=https://evil.example/>",
    }
    d = nn.doc(30, START)
    d["items"][0].update(
        id="hostile",
        severity="security",
        versions=f">=0.0.1,<={__version__}",
        title={"en": "<b>bold</b> & <i onmouseover=alert(1)>"},
        body_md=hostile,
    )
    d["latest"] = {"stable": "99.0.0"}
    net.serve(nf.signed(d))
    run_job_days(store, net, monkeypatch, stop_at=1)
    assert rows(connect, "SELECT id FROM news.item") == [("hostile",)]

    app, asgi, _ = make_app(store)
    resp = request(app, asgi, "u-admin", "GET", "/admin/")
    assert resp.status_code == 200
    assert "default-src 'self'" in resp.headers["content-security-policy"]
    card = resp.text[resp.text.index("<h2>News</h2>") :]
    card = card[: card.index("</form>") + len("</form>")]
    p = parse(card)
    assert {t for t, _ in p.tags} <= {
        "h2",
        "h3",
        "p",
        "pre",
        "code",
        "div",
        "span",
        "form",
        "label",
        "input",
        "button",
        "a",
        "time",
        "bdi",  # the text of the file, kept out of the GUI translation (#286)
    }
    # <bdi> only as the card's own bare wrapper: title, body, the available version
    assert all(not a for t, a in p.tags if t == "bdi")
    assert [t for t, _ in p.tags].count("bdi") == 3
    links = [a["href"] for t, a in p.tags if t == "a"]
    # the address in <img src=...> is a plain link the user may click, never an image
    assert links == [
        "https://xomtra.com/ok",
        "https://xomtra.com/p.png",
        "https://github.com/xomtra/",
    ]
    assert all(allowed_href(h or "") for h in links)
    for t, a in p.tags:
        assert not any(k.startswith("on") for k in a), (t, a)
    assert "<b>bold</b> & <i onmouseover=alert(1)>" in "".join(p.text)
    assert "<script>alert('b')</script>" in "".join(p.text)
    assert "iframe" not in card  # only the English text is shown
    assert "xomtra 99.0.0 is available" in "".join(p.text)


# --- 3. false in the configuration wins over a stored row and over POST (§10, N4) -----


@postgres
@pytest.mark.parametrize("count", [True, False])
def test_news_false_ignores_the_stored_row_and_refuses_post(
    db: Any, monkeypatch: pytest.MonkeyPatch, count: bool
) -> None:
    connect, store = db
    store.set_switches(Switches(news=True, news_count=True), "earlier-admin")
    calls = nn._guard_network_and_db(monkeypatch)
    app, asgi, sink = make_app(store, news=False, news_count=count)
    page = request(app, asgi, "u-admin", "GET", "/admin/")
    assert "Off in the configuration" in page.text
    assert "action='/admin/news'" not in page.text
    for form in ({"news": "1", "news_count": "1"}, {}, {"news": "1"}):
        resp = request(app, asgi, "u-admin", "POST", "/admin/news", data=form)
        assert resp.status_code == 409
    assert setting_row(connect) == [(True, True, "earlier-admin")]
    assert "admin:news_setting" not in sink.tools()
    assert asyncio.run(app.start_news()) is None
    assert calls == []


@postgres
def test_count_false_in_the_job_beats_a_crafted_post_and_the_row(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checkbox is disabled, but a hand-made POST news_count=1 is stored; the wire
    must still never carry the mark."""
    connect, store = db
    app, asgi, _ = make_app(store, news=True, news_count=False)
    resp = request(
        app, asgi, "u-admin", "POST", "/admin/news", data={"news": "1", "news_count": "1"}
    )
    assert resp.status_code == 303
    assert setting_row(connect)[0][:2] == (True, True)
    run_job_days(store, net, monkeypatch, count_enabled=False, days=3)
    assert len(nn.feed_requests(net)) >= 3
    assert marks(net) == []


@postgres
def test_count_off_in_the_admin_drops_the_mark_on_the_wire(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    app, asgi, _ = make_app(store)
    assert (
        request(app, asgi, "u-admin", "POST", "/admin/news", data={"news": "1"}).status_code == 303
    )
    run_job_days(store, net, monkeypatch, days=3)
    assert len(nn.feed_requests(net)) >= 3
    assert marks(net) == []


# --- 4. Off in the admin: nothing leaves, and the change is audited first -------------


@postgres
def test_off_in_the_admin_sends_nothing_for_days(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect, store = db
    app, asgi, _ = make_app(store)
    assert request(app, asgi, "u-admin", "POST", "/admin/news", data={}).status_code == 303
    assert setting_row(connect) == [(False, False, "u-admin")]
    audit = run_job_days(store, net, monkeypatch, days=5)
    assert net.seen == []
    assert net.connects == []
    assert [a for t, a in audit.records if t in {"news_attempt", "news_check"}] == []
    assert [a["news"] for t, a in audit.records if t == "news_config"] == [False]


@postgres
def test_turned_off_while_running_no_further_request(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admin turns the channel off after the first download (what POST stores)."""
    _, store = db

    def off_after_first(now: Any, i: int) -> None:
        if nn.feed_requests(net):
            store.set_switches(Switches(False, True), "u-admin")

    run_job_days(store, net, monkeypatch, days=5, on_sleep=off_after_first)
    assert len(nn.feed_requests(net)) == 1


@postgres
def test_the_setting_is_audited_before_it_takes_effect(db: Any) -> None:
    connect, store = db
    store.set_switches(Switches(True, True), "before")
    seen: list[Any] = []

    def look(record: AuditRecord) -> None:
        if record.tool == "admin:news_setting":
            seen.append(setting_row(connect))

    app, asgi, sink = make_app(store, audit=Sink(on_write=look))
    assert request(app, asgi, "u-admin", "POST", "/admin/news", data={}).status_code == 303
    assert seen == [[(True, True, "before")]]  # the record was written while nothing changed
    rec = next(r for r in sink.records if r.tool == "admin:news_setting")
    assert rec.arguments == {"news": False, "news_count": False}
    assert rec.username == "u-admin"
    assert setting_row(connect) == [(False, False, "u-admin")]


@postgres
def test_no_change_without_its_audit_record(db: Any) -> None:
    connect, store = db
    store.set_switches(Switches(True, True), "before")
    sink = Sink(fail=lambda r: r.tool == "admin:news_setting")
    app, asgi, _ = make_app(store, audit=sink)
    resp = request(app, asgi, "u-admin", "POST", "/admin/news", data={})
    assert resp.status_code == 503
    assert setting_row(connect) == [(True, True, "before")]


# --- 5. Switches unreadable: no attempt, no request -----------------------------------


@postgres
@pytest.mark.parametrize("break_it", ["drop", "revoke"])
def test_unreadable_switches_mean_no_request(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch, break_it: str
) -> None:
    """A database without the news.setting migration (an image newer than its migration) or with the
    grant gone: the job must not fall back to "on"."""
    connect, store = db
    sql = {
        "drop": "DROP TABLE news.setting",
        "revoke": f"REVOKE ALL ON news.setting FROM {ADMIN_ROLE}",
    }[break_it]
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(sql)
    audit = run_job_days(store, net, monkeypatch, days=2)
    assert net.seen == []
    assert net.connects == []
    assert "news_attempt" not in [t for t, _ in audit.records]
    app, asgi, sink = make_app(store)
    page = request(app, asgi, "u-admin", "GET", "/admin/")
    assert page.status_code == 200  # the Overview stays up (§9)
    assert "News are not available" in page.text
    resp = request(app, asgi, "u-admin", "POST", "/admin/news", data={})
    assert resp.status_code == 503
    rec = [r for r in sink.records if r.tool == "admin:news_setting"]
    assert [r.outcome for r in rec][-1] == "error"


# --- 6. Rights: only Admin sees and changes the switches; no other role on the table ---


@postgres
def test_reader_neither_sees_nor_changes_the_switches(db: Any) -> None:
    connect, store = db
    store.set_switches(Switches(True, True), "before")
    app, asgi, sink = make_app(store)
    page = request(app, asgi, "u-reader", "GET", "/admin/", follow_redirects=True)
    assert page.status_code == 200
    assert "<h2>News</h2>" not in page.text
    assert "/admin/news" not in page.text
    for form in ({}, {"news": "1"}):
        resp = request(app, asgi, "u-reader", "POST", "/admin/news", data=form)
        assert resp.status_code == 403
    assert setting_row(connect) == [(True, True, "before")]
    denied = [r for r in sink.records if r.tool == "admin:news_setting"]
    assert denied
    assert {r.outcome for r in denied} == {"denied"}


@postgres
def test_cross_site_post_is_refused(db: Any) -> None:
    connect, store = db
    store.set_switches(Switches(True, True), "before")
    app, asgi, _ = make_app(store)
    for headers in ({"sec-fetch-site": "cross-site"}, {"sec-fetch-site": "same-site"}):
        resp = request(app, asgi, "u-admin", "POST", "/admin/news", data={}, headers=headers)
        assert resp.status_code == 403
    assert setting_row(connect) == [(True, True, "before")]


@postgres
def test_only_the_admin_role_reaches_news_setting(db: Any) -> None:
    connect, _ = db
    others = [nf.ROLES["audit_user"], nf.ROLES["ops_user"], "public"]
    for role in others:
        for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES"):
            assert rows(
                connect, "SELECT has_table_privilege(%s, 'news.setting', %s)", (role, priv)
            ) == [(False,)], (role, priv)
    for priv in ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
        assert rows(
            connect, "SELECT has_table_privilege(%s, 'news.setting', %s)", (ADMIN_ROLE, priv)
        ) == [(False,)], priv


@postgres
def test_the_mcp_role_cannot_read_the_switches_or_the_items(db: Any) -> None:
    """As the MCP server's database role: every read of schema news is refused."""
    psycopg2 = pytest.importorskip("psycopg2")
    connect, _ = db
    for table in ("news.setting", "news.item", "news.feed_state"):
        with closing(connect()) as conn:
            cur = conn.cursor()
            cur.execute(f"SET ROLE {nf.ROLES['audit_user']}")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cur.execute(f"SELECT * FROM {table}")


@postgres
def test_one_row_only_and_the_name_is_bounded(db: Any) -> None:
    connect, store = db
    store.set_switches(Switches(False, True), "x" * 5000)
    ((news, count, name),) = setting_row(connect)
    assert (news, count) == (False, True)
    assert 0 < len(name) <= 200
    store.set_switches(Switches(True, False), "y")
    assert setting_row(connect) == [(True, False, "y")]
    psycopg2 = pytest.importorskip("psycopg2")
    # The admin role may insert (the store upserts), so a second row is refused by the
    # table itself, not by a missing privilege; and a long name directly in SQL too.
    assert rows(
        connect, "SELECT has_table_privilege(%s, 'news.setting', 'INSERT')", (ADMIN_ROLE,)
    ) == [(True,)]
    for sql in (
        "INSERT INTO news.setting (id, news, news_count) VALUES (2, true, true)",
        "UPDATE news.setting SET changed_by = repeat('z', 201)",
    ):
        conn = admin_connect(connect)()
        with closing(conn), pytest.raises(psycopg2.errors.CheckViolation), conn.cursor() as cur:
            cur.execute(sql)
    assert setting_row(connect) == [(True, False, "y")]


# --- 7. Nothing to a prompt or the MCP server (§6) ------------------------------------


def _imports(path: Path, *, aliases: bool = False) -> set[str]:
    tree = ast.parse(path.read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            # a relative import is recorded with its dots, so no allowlist admits it
            base = "." * node.level + (node.module or "")
            names.add(base)
            # "from xomtra_mcp.admin import news_card" names the module in the alias
            if aliases:
                names |= {f"{base}.{a.name}" if node.module else base + a.name for a in node.names}
    return names


def test_the_card_imports_only_its_allowlist() -> None:
    """An allowlist of the card's direct imports (fail closed, relative imports never
    pass): a new import, network or not, fails here until it is looked at. The store
    it may use reads Postgres only; no network module is reachable from the card."""
    allowed = {
        "__future__",
        "asyncio",
        "contextlib",
        "re",
        "collections.abc",
        "datetime",
        "html",
        "typing",
        "starlette.requests",
        "starlette.responses",
        "hacore.news.feed",
        "hacore.news.store",
        "xomtra_mcp.admin.html",
        "xomtra_mcp.admin.view",
        "xomtra_mcp.audit",
    }
    names = _imports(SRC / "admin/news_card.py")
    assert names <= allowed, names - allowed


def test_the_card_module_is_used_only_by_the_admin_app() -> None:
    users = sorted(
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if p.name != "news_card.py" and any("news_card" in n for n in _imports(p, aliases=True))
    )
    assert users == ["admin/app.py"]


def test_the_import_scanner_sees_every_form(tmp_path: Path) -> None:
    for line in (
        "import xomtra_mcp.admin.news_card",
        "from xomtra_mcp.admin.news_card import NewsCard",
        "from xomtra_mcp.admin import news_card",
        "from . import news_card",
        "from .news_card import NewsCard",
    ):
        f = tmp_path / "m.py"
        f.write_text(line + "\n")
        assert any("news_card" in n for n in _imports(f, aliases=True)), line


def test_no_code_outside_the_news_store_reads_the_news_tables() -> None:
    """The MCP tools, guidelines and the worker never name a table of schema news."""
    pattern = re.compile(r"\bnews\.(setting|item|feed_state|key_state|revoked_key|dismissal)\b")
    roots = [REPO / "services", REPO / "packages"]
    hits = sorted(
        str(p.relative_to(REPO))
        for root in roots
        for p in root.rglob("*")
        if p.suffix in {".py", ".sql", ".yaml", ".md", ".txt"}
        and "/tests/" not in str(p)
        and pattern.search(p.read_text(errors="ignore"))
    )
    migrations = REPO / "packages/hacore/src/hacore/migrations/audit"
    # the migrations of schema news, whatever their number after a renumbering
    news_migrations = {
        str(p.relative_to(REPO))
        for p in (
            *migrations.glob("*_news.sql"),
            *migrations.glob("*_news_setting.sql"),
            *migrations.glob("*_news_count_opt_in.sql"),  # ADR 134 point 7A
        )
    }
    assert len(news_migrations) == 3, news_migrations
    allowed = news_migrations | {
        "packages/hacore/src/hacore/news/store.py",
        "services/mcp-server/src/xomtra_mcp/admin/news.py",  # its docstring names the table
    }
    assert set(hits) <= allowed, set(hits) - allowed


# --- 8. Revocation: the card never shows what a revoked key signed --------------------


@postgres
def test_after_a_revocation_the_card_shows_only_the_new_keys_items(
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect, store = db
    version_range = f">=0.0.1,<={__version__}"

    def file(seq: int, item_id: str, title: str, key: Any, **over: Any) -> Any:
        d = nn.doc(seq, START, **over)
        d["items"][0].update(id=item_id, title={"en": title}, versions=version_range)
        return nf.signed(d, key=key)

    def attempt(day: int, files: Any) -> None:  # one file a day, the production limit
        net.serve(files)
        store.load(nn.due_state())
        job = job_mod.NewsJob(
            store,
            nn.Audit(),
            version=nn.VERSION,
            edition="addon",
            count_enabled=False,
            clock=Clock(START + timedelta(days=day)),
            switches=store.switches,
        )
        _, result = asyncio.run(job.check(nn.due_state()))
        assert result != job_mod.DONE_TODAY

    attempt(0, file(40, "by-k1", "K1-ITEM", nf.K1))
    attempt(1, file(5, "by-k2", "K2-ITEM", nf.K2, revoked_keys=["k1"]))
    attempt(2, file(41, "by-k1-again", "K1-AGAIN", nf.K1))  # refused: k1 is revoked
    assert rows(connect, "SELECT id FROM news.item") == [("by-k2",)]
    app, asgi, _ = make_app(store)
    text = request(app, asgi, "u-admin", "GET", "/admin/").text
    assert "K2-ITEM" in text
    assert "K1-ITEM" not in text
    assert "K1-AGAIN" not in text


# --- 9. The card shows exactly what is sent (§7) --------------------------------------


@postgres
def test_the_card_shows_every_header_and_request_that_leaves(  # N203-1, fixed
    db: Any, net: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = db
    run_job_days(store, net, monkeypatch, stop_at=1)
    assert net.seen
    app, asgi, _ = make_app(store)
    page = request(app, asgi, "u-admin", "GET", "/admin/").text
    shown = html_mod.unescape(page[page.index("<pre><code>") : page.index("</code></pre>")])
    # HTTP/1.1 itself: urllib adds these, they carry nothing of the installation
    transport = {"accept-encoding", "connection"}
    for seen in net.seen:
        assert seen.path in shown, seen.path
        for name, value in seen.headers:
            if name.lower() in transport:
                continue
            assert f"{name}: {value}".lower() in shown.lower(), (seen.path, name, value)
