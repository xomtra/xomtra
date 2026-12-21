"""The card News on the Overview (ADR 075 part 2b): plain text with allowlisted links,
the items that apply, the switches of the admin GUI and "configuration AND admin"."""

from __future__ import annotations

import asyncio
import dataclasses
import random
import re
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any

import pytest

from hacore.news.feed import Item, Trust
from hacore.news.fetch import FetchError
from hacore.news.schedule import State, after_attempt
from hacore.news.store import Shown, Switches
from xomtra_mcp.admin import i18n, view
from xomtra_mcp.admin import news as job_mod
from xomtra_mcp.admin.news import NewsJob
from xomtra_mcp.admin.news_card import _LINK, NewsCard, applies, render_text, version_matches
from xomtra_mcp.audit import AuditError

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


# --- rendering: escaped text, links only from the allowlist (§5) ----------------------


class Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))


def tags(html: str) -> list[tuple[str, dict[str, str | None]]]:
    p = Tags()
    p.feed(html)
    p.close()
    return p.tags


XSS = [
    "<script>alert(1)</script>",
    '"><img src=x onerror=alert(1)>',
    "<a href='javascript:alert(1)'>x</a>",
    "[click](javascript:alert(1))",
    "[x](data:text/html;base64,PHNjcmlwdD4=)",
    "<svg/onload=alert(1)>",
    "<iframe src=https://xomtra.com/></iframe>",
    "&lt;script&gt;",
    'https://xomtra.com/a"onmouseover=alert(1)',
    "https://xomtra.com/a'onmouseover='alert(1)",
    "https://xomtra.com/<script>",
    "<style>*{display:none}</style>",
    "![img](https://xomtra.com/pixel.png)",
]
NOT_LINKS = [
    "http://xomtra.com/",
    "HTTPS://XOMTRA.COM/",
    "https://xomtra.com.evil.example/",
    "https://xomtra.com@evil.example/",
    "https://evil.example/https://xomtra.com/",
    "https://xomtra.com:8443/",
    "https://xomtra.com/../evil",
    "https://xomtra.com/a/./b",
    "https://xomtra.com/%2e%2e/evil",
    "https://xomtra.com/a?b=c",
    "https://xomtra.com\\@evil.example",
    "https://github.com/xomtraevil/x",
    "https://github.com/other/xomtra",
    "https://home-assistant.io/",
    "https://xomtra.com/.well-known/x",
    "https://xomtra.\u0441om/",  # Cyrillic es
]
LINKS = [
    ("see https://xomtra.com/blog/release-0-13/.", "https://xomtra.com/blog/release-0-13/"),
    ("https://github.com/xomtra/xomtra/releases", "https://github.com/xomtra/xomtra/releases"),
    (
        "(https://www.home-assistant.io/integrations/recorder#purge)",
        "https://www.home-assistant.io/integrations/recorder#purge",
    ),
    ("[notes](https://xomtra.com/changelog)", "https://xomtra.com/changelog"),
]


@pytest.mark.parametrize("text", XSS + NOT_LINKS)
def test_hostile_or_foreign_text_never_becomes_markup_or_a_link(text: str) -> None:
    html = render_text(text)
    for tag, attrs in tags(html):
        assert tag == "a"
        assert set(attrs) == {"href", "target", "rel"}
        assert _LINK.fullmatch(attrs["href"] or "")
    if text in NOT_LINKS:
        assert tags(html) == []
    bare = re.sub(
        r'<a href="[^"<>]*" target="_blank" rel="noopener noreferrer nofollow">|</a>', "", html
    )
    assert "<" not in bare


@pytest.mark.parametrize(("text", "href"), LINKS)
def test_allowlisted_links_become_links(text: str, href: str) -> None:
    (a,) = tags(render_text(text))
    assert a == (
        "a",
        {"href": href, "target": "_blank", "rel": "noopener noreferrer nofollow"},
    )


def test_text_around_links_is_kept_escaped() -> None:
    html = render_text("a <b> https://xomtra.com/x & c\nnext")
    assert html == (
        'a &lt;b&gt; <a href="https://xomtra.com/x" target="_blank" '
        'rel="noopener noreferrer nofollow">https://xomtra.com/x</a> &amp; c\nnext'
    )


# --- which items apply ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("versions", "version", "ok"),
    [
        (">=0.12.0", "0.13.0", True),
        (">=0.12.0,<0.13.1", "0.13.1", False),
        ("<0.13.0", "0.13.0-rc.1", True),
        ("=0.13.0", "0.13.0", True),
        ("0.13.0", "0.13.1", False),
        (">=0.12.0", "dev", False),
    ],
)
def test_version_range(versions: str, version: str, ok: bool) -> None:
    assert version_matches(versions, version) is ok


def item(**kw: Any) -> Item:
    values: dict[str, Any] = {
        "id": "a-1",
        "severity": "info",
        "editions": ("addon",),
        "versions": ">=0.1.0",
        "published": NOW - timedelta(days=1),
        "expires": NOW + timedelta(days=5),
        "title": {"en": "Title <i>", "cs": "Nadpis"},
        "body_md": {"en": "Body <script>x</script> https://xomtra.com/x", "cs": "Tělo"},
    }
    values.update(kw)
    return Item(**values)


@pytest.mark.parametrize(
    ("kw", "ok"),
    [
        ({}, True),
        ({"editions": ("compose",)}, False),
        ({"published": NOW + timedelta(hours=1)}, False),
        ({"expires": NOW}, False),
        ({"versions": "<0.1.0"}, False),
    ],
)
def test_applies(kw: dict[str, Any], ok: bool) -> None:
    assert applies(item(**kw), edition="addon", version="0.13.0", now=NOW) is ok


# --- the card and its switches -------------------------------------------------------


# An administrator ticked both boxes (the count is opt-in since ADR 134 point 7A: the
# default Switches() has it off); the configuration allows both unless a test says not.
ON = Switches(news=True, news_count=True)


class Store:
    def __init__(self, switches: Switches | None = None, shown: Shown | None = None) -> None:
        self.stored = switches or ON
        self.data = shown or Shown()
        self.writes: list[tuple[Switches, str]] = []
        self.down = False

    def switches(self) -> Switches:
        if self.down:
            raise RuntimeError("database down")
        return self.stored

    def set_switches(self, switches: Switches, by_whom: str) -> None:
        if self.down:
            raise RuntimeError("database down")
        self.writes.append((switches, by_whom))
        self.stored = switches

    def shown(self) -> Shown:
        if self.down:
            raise RuntimeError("database down")
        return dataclasses.replace(self.data, switches=self.stored)


class Audit:
    def __init__(self, *, down: bool = False) -> None:
        self.records: list[tuple[str, dict[str, Any]]] = []
        self.down = down

    async def __call__(self, tool: str, user: Any = None, **kw: Any) -> None:
        if self.down:
            raise AuditError("down")
        self.records.append((tool, kw))


def card(
    store: Store | None,
    audit: Audit | None = None,
    form: dict[str, str] | None = None,
    configured: Switches | None = None,
) -> NewsCard:
    async def read_form(_: Any) -> dict[str, str]:
        return form or {}

    return NewsCard(
        store,
        audit or Audit(),
        read_form,
        news=(configured or ON).news,
        news_count=(configured or ON).news_count,
        version="0.13.0",
        edition="addon",
        clock=lambda: NOW,
    )


def shown(*items: Item, **kw: Any) -> Shown:
    values: dict[str, Any] = {
        "last_attempt_at": NOW - timedelta(hours=2),
        "last_result": "ok seq=3 key=k1",
        "last_success_at": NOW - timedelta(hours=2),
        "expires": NOW + timedelta(days=7),
        "latest": {"stable": "0.13.2"},
        "items": items,
    }
    values.update(kw)
    return Shown(**values)


def test_card_shows_the_request_the_items_and_the_switches() -> None:
    html = asyncio.run(card(Store(shown=shown(item(), item(id="b", editions=("compose",))))).html())
    assert "User-Agent: xomtra/0.13.0 (addon)" in html
    assert "X-Xomtra-Count: 1" in html
    assert "Title &lt;i&gt;" in html
    assert "Nadpis" not in html
    assert "&lt;script&gt;" in html
    assert "<script" not in html
    assert html.count("<h3") == 1  # the compose item does not apply
    assert "xomtra <bdi>0.13.2</bdi> is available." in html
    assert "name=news value=1 checked" in html


@pytest.mark.parametrize("lang", [g for g in i18n.LANGS if g != "en"])
def test_card_is_translated_and_the_items_are_not(lang: str) -> None:
    """The whole card follows the GUI language (no "Uložit" in an English card, nor
    English left in a translated one); an item comes in the GUI language when the file
    has it, else English, and the GUI translation never touches its text."""
    own = item(  # an item in every GUI language: shown in the GUI language
        title={"en": "Title", **{g: f"Title-{g}" for g in ("cs", "de", "pl", "nl")}},
        body_md={"en": "Body", **{g: f"Body-{g}" for g in ("cs", "de", "pl", "nl")}},
    )
    english = item(
        id="b",
        title={"en": "News"},
        body_md={"en": "Update: News are off in the configuration. **Save**"},
    )
    token = view.current.set(view.View(lang=lang))
    try:
        page = asyncio.run(card(Store(shown=shown(own, english))).html())
        page += asyncio.run(card(Store(), configured=Switches(news=True, news_count=False)).html())
        page += asyncio.run(card(Store(), configured=Switches(news=False)).html())
    finally:
        view.current.reset(token)
    out = i18n.translate(page, lang)
    # the same word in that language, nowhere else
    same = {"de": {"Information", "Update"}, "nl": {"Update"}}.get(lang, set())
    english_left = (nodes(page) & nodes(out)) - same
    assert not english_left, english_left
    assert f"<bdi>Title-{lang}</bdi>" in out
    assert f"<bdi>Body-{lang}</bdi>" in out
    assert "<bdi>News</bdi>" in out  # an item without the language: English, untouched
    assert "<bdi>Update: News are off in the configuration. <strong>Save</strong></bdi>" in out
    assert i18n.translate(page, "en") == page


class Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def nodes(page: str) -> set[str]:
    """The texts of a page a translation must change: no values (code, pre, bdi, time)."""
    text = Text()
    text.feed(re.sub(r"<(code|pre|bdi|time)\b[^>]*>.*?</\1>", "", page, flags=re.DOTALL))
    return {t.strip() for t in text.parts if t.strip()} - {"xomtra", "·", "-", ".", ","}


def test_card_hides_items_of_an_expired_file() -> None:
    html = asyncio.run(card(Store(shown=shown(item(), expires=NOW))).html())
    assert "<h3" not in html
    assert "has expired" in html


def test_off_in_the_admin_shows_no_request_and_no_items() -> None:
    html = asyncio.run(card(Store(Switches(news=False), shown(item()))).html())
    assert "Off in the admin GUI" in html
    assert "GET /v1/feed.json" not in html
    assert "<h3" not in html
    assert "name=news value=1>" in html  # unchecked, can be turned on again


def test_count_off_in_the_configuration_cannot_be_turned_on() -> None:
    html = asyncio.run(card(Store(), configured=Switches(news_count=False)).html())
    assert "X-Xomtra-Count" not in html
    assert "name=news_count value=1 disabled" in html


def test_count_off_in_the_admin_drops_the_mark_from_the_request() -> None:
    html = asyncio.run(card(Store(Switches(news_count=False))).html())
    assert "X-Xomtra-Count" not in html
    assert "GET /v1/feed.json" in html


def test_database_down_keeps_the_overview_up() -> None:
    store = Store()
    store.down = True
    html = asyncio.run(card(store).html())
    assert "not available" in html
    assert "<form" not in html


async def render(_: Any, __: Any, *, note: str = "", status_code: int = 200) -> Any:
    return (status_code, note)


@pytest.mark.parametrize(
    ("form", "wanted"),
    [
        ({"news": "1", "news_count": "1"}, Switches(True, True)),
        ({"news": "1"}, Switches(True, False)),
        ({}, Switches(False, False)),
        ({"news": "on", "news_count": "yes"}, Switches(False, False)),
    ],
)
def test_post_audits_then_stores(form: dict[str, str], wanted: Switches) -> None:
    store, audit = Store(), Audit()
    response = asyncio.run(card(store, audit, form).post(None, {"username": "ann"}, render))  # type: ignore[arg-type]
    assert response.status_code == 303
    assert store.writes == [(wanted, "ann")]
    assert audit.records == [
        ("news_setting", {"arguments": {"news": wanted.news, "news_count": wanted.news_count}})
    ]


def test_count_off_in_the_configuration_keeps_the_admins_own_choice() -> None:
    """N203-2: the disabled box sends nothing; the stored choice stays as it was."""
    for stored in (True, False):
        store = Store(Switches(news=True, news_count=stored))
        c = card(store, Audit(), {"news": "1"}, configured=Switches(news_count=False))
        asyncio.run(c.post(None, {"username": "ann"}, render))  # type: ignore[arg-type]
        assert store.writes == [(Switches(True, stored), "ann")]


def test_the_card_names_both_requests_and_every_header() -> None:
    lines = card(Store()).request_lines(count=True)
    assert "GET /v1/feed.json HTTP/1.1" in lines
    assert "GET /v1/feed.json.minisig HTTP/1.1" in lines
    assert lines.count("Accept: application/json") == 2
    assert lines.count("X-Xomtra-Count") == 1


def test_post_with_the_audit_down_changes_nothing() -> None:
    store = Store()
    result = asyncio.run(card(store, Audit(down=True), {}).post(None, {}, render))  # type: ignore[arg-type]
    assert result[0] == 503
    assert store.writes == []


def test_post_with_the_store_down_is_recorded_as_an_error() -> None:
    store, audit = Store(), Audit()
    store.down = True
    result = asyncio.run(card(store, audit, {}).post(None, {}, render))  # type: ignore[arg-type]
    assert result[0] == 503
    assert [r[1].get("outcome") for r in audit.records] == [None, "error"]
    assert audit.records[1][1]["error"] == "RuntimeError"


@pytest.mark.parametrize("form", [{"news": "1", "news_count": "1"}, {}])
def test_false_in_the_configuration_wins_over_the_admin(form: dict[str, str]) -> None:
    """XOMTRA_NEWS=false: the card says so, offers no switch and refuses a change (N4)."""
    store, audit = Store(), Audit()
    c = card(store, audit, form, configured=Switches(news=False))
    html = asyncio.run(c.html())
    assert "Off in the configuration" in html
    assert "<form" not in html
    result = asyncio.run(c.post(None, {}, render))  # type: ignore[arg-type]
    assert result[0] == 409
    assert store.writes == []
    assert audit.records == []


# --- the job follows the switches (configuration AND admin) --------------------------


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class Stop(BaseException):
    pass


def run_job(
    switches: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    count_enabled: bool = True,
    hours: int = 72,
    attempts: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[str, dict[str, Any]]]]:
    clock, audit = Clock(), []
    attempts = [] if attempts is None else attempts

    class MemoryStore:
        state: State | None = None

        def load(self, initial: State) -> Any:
            self.state = self.state or initial
            return self.state, None

    store = MemoryStore()

    def fake_attempt(_: Any, state: State, now: datetime, **kw: Any) -> tuple[State, str]:
        attempts.append(kw)
        new = after_attempt(state, now, ok=True, responded=True, marked=False)
        store.state = new
        return new, "ok"

    async def write(tool: str, arguments: dict[str, Any]) -> None:
        audit.append((tool, arguments))

    async def sleep(seconds: float) -> None:
        await clock.sleep(seconds)
        if clock.now > NOW + timedelta(hours=hours):
            raise Stop

    monkeypatch.setattr(job_mod.news, "attempt", fake_attempt)
    job = NewsJob(
        store,  # type: ignore[arg-type]
        write,
        version="0.13.0",
        edition="addon",
        count_enabled=count_enabled,
        clock=clock,
        rng=random.Random(5),  # noqa: S311 - reproducible schedule
        sleep=sleep,
        switches=switches,
    )
    with pytest.raises(Stop):
        asyncio.run(job.run())
    return attempts, audit


def test_off_in_the_admin_means_no_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts, audit = run_job(lambda: Switches(news=False), monkeypatch)
    assert attempts == []
    assert next(a for t, a in audit if t == "news_config")["news"] is False


def test_count_off_in_the_admin_or_the_configuration_drops_the_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Off by the administrator, forbidden by the configuration, or never chosen (opt-in,
    # ADR 134 point 7A): no mark.
    cases = [(Switches(news_count=False), True), (ON, False), (Switches(), True)]
    for switches, configured in cases:
        attempts, _ = run_job(lambda s=switches: s, monkeypatch, count_enabled=configured)
        assert attempts
        assert all(a["count_enabled"] is False for a in attempts)
    attempts, _ = run_job(lambda: ON, monkeypatch)
    assert attempts
    assert all(a["count_enabled"] is True for a in attempts)


def test_switches_unreadable_means_no_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    def down() -> Switches:
        raise RuntimeError("database down")

    attempts, audit = run_job(down, monkeypatch)
    assert attempts == []
    assert audit == []


def test_turned_off_while_running_stops_the_next_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[dict[str, Any]] = []
    _, audit = run_job(
        lambda: Switches(news=len(attempts) < 2), monkeypatch, hours=24 * 6, attempts=attempts
    )
    configs = [a["news"] for t, a in audit if t == "news_config"]
    assert configs == [True, False]
    assert len(attempts) == 2


def test_check_itself_reads_the_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    """#203 AI review: every caller of check() (a later "check now" too) is gated."""
    sent: list[Any] = []
    monkeypatch.setattr(job_mod.news, "attempt", lambda *a, **kw: sent.append(kw))
    records: list[str] = []

    async def write(tool: str, _: dict[str, Any]) -> None:
        records.append(tool)

    def job(switches: Any) -> NewsJob:
        return NewsJob(
            None,  # type: ignore[arg-type]
            write,
            version="0.13.0",
            edition="addon",
            count_enabled=True,
            switches=switches,
        )

    state = State(first_due=NOW)
    assert asyncio.run(job(lambda: Switches(news=False)).check(state)) == (
        state,
        "off in the admin GUI",
    )

    def down() -> Switches:
        raise RuntimeError("database down")

    with pytest.raises(RuntimeError):
        asyncio.run(job(down).check(state))
    assert sent == []
    assert records == []


def test_a_job_needs_a_source_of_the_switches() -> None:
    with pytest.raises(TypeError):
        NewsJob(None, None, version="0", edition="addon", count_enabled=True)  # type: ignore[call-arg,arg-type]


# --- "check now" (part 2b-2) ----------------------------------------------------------


def test_check_now_is_offered_only_when_the_channel_is_on() -> None:
    assert "/news/check" in asyncio.run(card(Store()).html())
    assert "/news/check" not in asyncio.run(card(Store(Switches(news=False))).html())
    assert "/news/check" not in asyncio.run(card(Store(), configured=Switches(news=False)).html())


def test_check_now_audits_first_and_shows_the_result() -> None:
    audit, calls = Audit(), []

    async def run() -> str:
        calls.append(list(audit.records))
        return "ok seq=3 key=k1 <b>"

    status, note = asyncio.run(card(Store(), audit).check_now(None, {}, render, run))  # type: ignore[arg-type]
    assert calls == [[("news_check_now", {})]]
    assert status == 200
    assert "ok seq=3 key=k1 &lt;b&gt;" in note


def test_check_now_with_false_in_the_configuration_uses_no_job() -> None:
    """N4 of the 2a tests: XOMTRA_NEWS=false is not bypassed by "check now", even if a
    job were passed."""
    audit, calls = Audit(), []

    async def run() -> str:
        calls.append(1)
        return "ok"

    c = card(Store(), audit, configured=Switches(news=False))
    status, note = asyncio.run(c.check_now(None, {}, render, run))  # type: ignore[arg-type]
    assert status == 409
    assert "configuration" in note
    assert calls == []
    assert audit.records == []


def test_check_now_without_a_job_names_the_missing_database() -> None:
    audit = Audit()
    status, note = asyncio.run(card(Store(), audit).check_now(None, {}, render, None))  # type: ignore[arg-type]
    assert status == 409
    assert "audit database" in note
    assert audit.records == []


def test_check_now_with_the_audit_down_attempts_nothing() -> None:
    calls = []

    async def run() -> str:
        calls.append(1)
        return "ok"

    status, _ = asyncio.run(card(Store(), Audit(down=True)).check_now(None, {}, render, run))  # type: ignore[arg-type]
    assert status == 503
    assert calls == []


def test_check_now_with_the_database_down_is_recorded_as_an_error() -> None:
    audit = Audit()

    async def run() -> str:
        raise RuntimeError("database down")

    status, _ = asyncio.run(card(Store(), audit).check_now(None, {}, render, run))  # type: ignore[arg-type]
    assert status == 503
    assert [r[1].get("outcome") for r in audit.records] == [None, "error"]


def test_a_check_after_todays_attempts_are_over_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At most the scheduled 1 to 4 requests a day, however often "check now" is
    pressed: the stored state decides, not the caller (ADR 075 §9)."""
    sent: list[Any] = []

    class DayStore:
        state = State(first_due=NOW - timedelta(days=1))

        def load(self, initial: State) -> tuple[State, Any]:
            return self.state, None

    store = DayStore()

    def fake_attempt(_: Any, state: State, now: datetime, **kw: Any) -> tuple[State, str]:
        sent.append(kw)
        store.state = after_attempt(store.state, now, ok=False, responded=True, marked=False)
        return store.state, "download failed: 503"

    monkeypatch.setattr(job_mod.news, "attempt", fake_attempt)

    async def write(tool: str, _: dict[str, Any]) -> None:
        pass

    job = NewsJob(
        store,  # type: ignore[arg-type]
        write,
        version="0.13.0",
        edition="addon",
        count_enabled=True,
        clock=lambda: NOW,
        switches=Switches,
    )
    results = [asyncio.run(job.check_now()) for _ in range(10)]
    assert len(sent) == 4
    assert results[4:] == [job_mod.DONE_TODAY] * 6


class SavingStore:
    """In memory, with save_attempt: the real news.attempt runs against it."""

    def __init__(self, *, readable: bool = True) -> None:
        self.state: State | None = None
        self.readable = readable

    def load(self, initial: State) -> tuple[State, Any]:
        if not self.readable:
            raise RuntimeError("database down")
        if self.state is None:
            self.state = initial
        return self.state, Trust()

    def save_attempt(
        self, state: State, now: datetime, result: str, feed: Any = None, **_: Any
    ) -> None:
        self.state = state


def real_job(store: SavingStore, monkeypatch: pytest.MonkeyPatch) -> tuple[NewsJob, list[Any]]:
    """The job with the real news.attempt; only the download is replaced (it fails)."""
    sent: list[Any] = []

    def download(*args: Any, **kw: Any) -> Any:
        sent.append(kw)
        raise FetchError("503", responded=True)

    monkeypatch.setattr(job_mod.news, "download", download)

    async def write(tool: str, _: dict[str, Any]) -> None:
        pass

    job = NewsJob(
        store,  # type: ignore[arg-type]
        write,
        version="0.13.0",
        edition="addon",
        count_enabled=True,
        clock=lambda: NOW,
        rng=random.Random(1),  # noqa: S311 - a test schedule
        switches=lambda: ON,
    )
    return job, sent


def test_check_now_and_scheduled_attempts_share_the_daily_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real attempt path: presses of "check now" mixed with scheduled attempts that
    hold a stale copy of the state still give at most 4 requests a day, and the count
    mark goes only once."""
    store = SavingStore()
    job, sent = real_job(store, monkeypatch)
    stale = State(first_due=NOW - timedelta(days=1))

    async def mixed() -> list[str]:
        out = []
        for i in range(10):
            if i % 2:
                out.append(await job.check_now())
            else:
                out.append((await job.check(stale))[1])
        return out

    results = asyncio.run(mixed())
    assert len(sent) == 4
    assert [kw.get("count") for kw in sent] == [True, False, False, False]
    assert results[4:] == [job_mod.DONE_TODAY] * 6
    assert store.state is not None
    assert store.state.done_day == NOW.date()


def test_a_state_read_failing_once_still_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The daily gate is fail-closed: a read that fails before the attempt sends
    nothing, even when the next read (inside attempt()) would succeed."""
    store = SavingStore()
    job, sent = real_job(store, monkeypatch)
    store.state = State(first_due=NOW - timedelta(days=1), done_day=NOW.date())
    loads = {"n": 0}
    real_load = store.load

    def flaky(initial: State) -> tuple[State, Any]:
        loads["n"] += 1
        if loads["n"] == 1:
            raise RuntimeError("transient")
        return real_load(initial)

    store.load = flaky  # type: ignore[method-assign]
    _, result = asyncio.run(job.check(State(first_due=NOW - timedelta(days=1))))
    assert (sent, result) == ([], "store unavailable")


def test_check_now_with_the_state_unreadable_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job, sent = real_job(SavingStore(readable=False), monkeypatch)

    _, result = asyncio.run(job.check(State(first_due=NOW - timedelta(days=1))))
    assert (sent, result) == ([], "store unavailable")
    with pytest.raises(RuntimeError):  # check_now: the state is not readable at all
        asyncio.run(job.check_now())
    assert sent == []


# --- formatting: a fixed subset after escaping (ADR 128) -------------------------------

A = 'target="_blank" rel="noopener noreferrer nofollow"'


@pytest.mark.parametrize(
    ("text", "html"),
    [
        ("We have **new releases**.", "We have <strong>new releases</strong>."),
        # no italic (B-V1): commands and globs stay as written
        ("*one* and _two_", "*one* and _two_"),
        ("rm *.bak* and *.tmp*", "rm *.bak* and *.tmp*"),
        ("snake_case_name and 2*3*4", "snake_case_name and 2*3*4"),
        ("`**not bold**`", "<code>**not bold**</code>"),
        ("**<b>x</b>**", "<strong>&lt;b&gt;x&lt;/b&gt;</strong>"),
        ("### Fixed\ntext", "<h4>Fixed</h4>text"),
        ("#### Small", "<h5>Small</h5>"),
        ("## Too big", "## Too big"),
        ("- a\n- **b**\n\nend", "<ul><li>a</li><li><strong>b</strong></li></ul>\nend"),
        ("1. one\n2. two", "<ol><li>one</li><li>two</li></ol>"),
        ("- a\n1. b", "<ul><li>a</li></ul><ol><li>b</li></ol>"),
        # no [label](url) (B-V2): a link always shows its whole address
        (
            "[the release](https://github.com/xomtra/xomtra/releases)",
            f'[the release](<a href="https://github.com/xomtra/xomtra/releases" {A}>'
            "https://github.com/xomtra/xomtra/releases</a>)",
        ),
        ("[x](https://evil.example/)", "[x](https://evil.example/)"),
        (
            "[**x**](https://xomtra.com/)",
            f'[<strong>x</strong>](<a href="https://xomtra.com/" {A}>https://xomtra.com/</a>)',
        ),
        (
            "![x](https://xomtra.com/p.png)",
            f'![x](<a href="https://xomtra.com/p.png" {A}>https://xomtra.com/p.png</a>)',
        ),
        ("**open and `code**`", "**open and <code>code**</code>"),
        ("<h4 onclick=x>", "&lt;h4 onclick=x&gt;"),
        # refused: link targets outside the allowlist or other schemes stay text
        ("[x](javascript:alert(1))", "[x](javascript:alert(1))"),
        (  # the allowed address alone is a link, as before ADR 128
            "[x](data:text/html,https://xomtra.com/)",
            f'[x](data:text/html,<a href="https://xomtra.com/" {A}>https://xomtra.com/</a>)',
        ),
        (  # a quote ends the address; it never reaches the attribute
            'https://xomtra.com/"onclick=1',
            f'<a href="https://xomtra.com/" {A}>https://xomtra.com/</a>&quot;onclick=1',
        ),
        ("https://xomtra.com/a?b=c", "https://xomtra.com/a?b=c"),
        (
            "</a><script>x</script> https://xomtra.com/",
            f'&lt;/a&gt;&lt;script&gt;x&lt;/script&gt; <a href="https://xomtra.com/" {A}>https://xomtra.com/</a>',
        ),
        # no link inside a code span; bold may wrap code and links (B-S1)
        ("`https://xomtra.com/`", "<code>https://xomtra.com/</code>"),
        (
            "**see https://xomtra.com/**",
            f'<strong>see <a href="https://xomtra.com/" {A}>https://xomtra.com/</a></strong>',
        ),
        ("**run `xomtra check`**", "<strong>run <code>xomtra check</code></strong>"),
        ("**a `b** c`", "**a <code>b** c</code>"),  # crossed: code wins (B-S2)
        # fenced code blocks (B-V1): text as it is, unclosed fence stays text
        (
            "```sh\nrm *.bak* **x**\n<b>\n```\nend",
            "<pre><code>rm *.bak* **x**\n&lt;b&gt;</code></pre>end",
        ),
        ("```\nopen", "```\nopen"),
        ("- a\n```\nb\n```", "<ul><li>a</li></ul><pre><code>b</code></pre>"),
        ("<strong>x</strong>", "&lt;strong&gt;x&lt;/strong&gt;"),
        # list items and headings go through the same inline path
        (
            "- see https://xomtra.com/a and `<b>`\n### [x](https://evil.example/)",
            f'<ul><li>see <a href="https://xomtra.com/a" {A}>https://xomtra.com/a</a> and '
            "<code>&lt;b&gt;</code></li></ul><h4>[x](https://evil.example/)</h4>",
        ),
        ("3. three", "<ol><li>three</li></ol>"),  # numbers are not kept (no attributes)
        # a blank line between items keeps one list (B-S3)
        ("1. one\n\n2. two\n\n3. three", "<ol><li>one</li><li>two</li><li>three</li></ol>"),
        ("- a\n\nend", "<ul><li>a</li></ul>\nend"),
    ],
)
def test_render_formats_a_fixed_subset_after_escaping(text: str, html: str) -> None:
    assert render_text(text) == html


def test_without_the_administrators_choice_the_count_is_off() -> None:
    """ADR 134 point 7A: no stored choice (or the stored default) leaves the box unticked
    and the request without the mark, also when the configuration allows it."""
    for stored in (Switches(), Switches(news=True)):
        html = asyncio.run(card(Store(stored)).html())
        assert "X-Xomtra-Count" not in html
        assert "name=news_count value=1>" in html  # unticked, not disabled
        assert "name=news value=1 checked" in html
