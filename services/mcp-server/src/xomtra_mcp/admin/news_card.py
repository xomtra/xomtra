"""The card News on the Overview (ADR 075 §5, §7, §10).

Shows what the channel sends, the last attempt, the items of the last verified file that
<<<<<<< HEAD
apply to this installation, and the two switches of the admin GUI. A news item is
escaped first; then a fixed subset of Markdown (headings, lists, bold, code) becomes
fixed tags without attributes (ADR 128), and only links that fully match the
allowlist below become ``<a>``; no HTML of the file is ever rendered. An item is shown
in the GUI language when the file has it, else in English (§2); the GUI translation
(``i18n.py``) leaves its text alone (``<bdi>``). Reads and writes the schema ``news``
=======
apply to this installation, and the two switches of the admin GUI. A news item is shown
as escaped plain text (no Markdown, no HTML); only links that fully match the allowlist
below become ``<a>``, every other text stays text. An item is shown in the GUI language
when the file has it, else in English (§2); the GUI translation (``i18n.py``) leaves its
text alone (``<bdi>``). Reads and writes the schema ``news``
>>>>>>> origin/main
through ``hacore.news.store``; it never downloads (only the job does, ``admin/news.py``).
``false`` in the configuration wins: with ``XOMTRA_NEWS=false`` the card offers no switch,
with ``XOMTRA_NEWS_COUNT=false`` the count box is disabled and keeps the stored choice.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from html import escape
from typing import Any, Protocol

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from hacore.news.feed import Item
from hacore.news.store import Shown, Switches
from xomtra_mcp.admin.html import e, fmt
from xomtra_mcp.admin.view import current, prefix
from xomtra_mcp.audit import AuditError

PATH = "/news"
CHECK_PATH = "/news/check"
HOST = "news.xomtra.com"
LANGUAGE = "en"  # the language of an item when the file lacks the GUI language (§2)
SEVERITY = {"info": "Information", "update": "Update", "security": "Security notice"}

Audit = Callable[..., Awaitable[None]]
Form = Callable[..., Awaitable[dict[str, str]]]
Render = Callable[..., Awaitable[Response]]
NOT_SAVED = "<p class=bad>Not saved: the settings store or audit is unavailable.</p>"


class Store(Protocol):
    def switches(self) -> Switches: ...
    def set_switches(self, switches: Switches, by_whom: str) -> None: ...
    def shown(self) -> Shown: ...


# A link: https only, one of three hosts, path segments of unreserved characters that do
# not start with a dot (no "." or ".." segments), no percent-encoding, query, userinfo,
# port or backslash; an optional plain fragment. Matched against the raw text, the match
# is escaped like everything else (#127 review: not the server's pattern).
_SEGMENT = r"/[A-Za-z0-9_~-][A-Za-z0-9._~-]{0,99}"
_LINK = re.compile(
    rf"https://(?:xomtra\.com|www\.home-assistant\.io|github\.com/xomtra)"
    rf"(?:{_SEGMENT}){{0,12}}/?(?:#[A-Za-z0-9-]{{1,64}})?",
    re.ASCII,
)
_CANDIDATE = re.compile(r"https://[^\s<>\"'`()\[\]{}|^]+", re.ASCII)
_TRAILING = ".,;:!?*_"
_SEMVER = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.]+))?", re.ASCII)
_BOUND = re.compile(r"(>=|<=|>|<|=)?(.+)", re.ASCII)


# Formatting (ADR 128, narrower B after the external review): the text is escaped first;
# fixed tags without attributes are then put around pieces of the escaped text. No HTML
# is ever parsed or let through. Bold, headings, lists, code and fenced code blocks; no
# italic (it rewrote commands such as rm *.bak*) and no [label](url), whose label could
# hide its target: a link is always the whole allowlisted address.
_TOKEN = re.compile(
    rf"`(?P<code>[^`\n]{{1,200}})`|(?P<url>{_CANDIDATE.pattern})",
    re.ASCII,
)
# Bold is applied after code spans and links are held aside, so it may wrap them; the
# inner class excludes "<" and NUL, so it never spans a tag (escaped text has no "<").
_BOLD = re.compile(r"\*\*(?=\S)([^*\n<]+?)(?<=\S)\*\*")
_HELD = re.compile(r"\x00(\d+)\x00")
_HEADING = re.compile(r"(#{3,4}) +(\S.*)")
_ITEM = re.compile(r"(?:(?P<ul>[-*])|(?P<ol>\d{1,3})\.) +(?P<text>\S.*)")
_FENCE = re.compile(r"```[A-Za-z0-9_-]{0,20}")


def _link(url: str) -> str:
    href = escape(url)
    return f'<a href="{href}" target="_blank" rel="noopener noreferrer nofollow">{href}</a>'


def _inline(text: str) -> str:
    """One line: code spans as they are, allowlisted addresses as ``<a>``, everything
    else escaped, then bold (which may wrap code and links)."""
    if "\x00" in text:  # the feed refuses control characters; never mix with markers
        return escape(text)
    held: list[str] = []
    out: list[str] = []
    pos = 0
    for m in _TOKEN.finditer(text):
        if m.group("code") is not None:
            html, stop = f"<code>{escape(m.group('code'))}</code>", m.end()
        else:
            url = m.group("url").rstrip(_TRAILING)
            if not _LINK.fullmatch(url):
                continue  # stays text
            html, stop = _link(url), m.start() + len(url)
        out.append(escape(text[pos : m.start()]))
        out.append(f"\x00{len(held)}\x00")
        held.append(html)
        pos = stop
    out.append(escape(text[pos:]))
    bold = _BOLD.sub(r"<strong>\1</strong>", "".join(out))
    return _HELD.sub(lambda m: held[int(m.group(1))], bold)


def render_text(text: str) -> str:
    """The body of a news item (ADR 075 §5, ADR 128): escaped text with headings
    (``###``, ``####``), lists, bold, code spans, fenced code blocks and allowlisted
    links. A blank line between two items of the same list keeps the list open."""
    lines = text.split("\n")
    out: list[str] = []
    open_list = ""
    blanks = 0  # blank lines seen inside an open list, emitted only if it closes
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if _FENCE.fullmatch(line) and "```" in lines[i:]:
            end = lines.index("```", i)
            block, i = lines[i:end], end + 1
            if open_list:
                out.append(f"</{open_list}>" + "\n" * blanks)
                open_list, blanks = "", 0
            out.append(f"<pre><code>{escape(chr(10).join(block))}</code></pre>")
            continue
        if open_list and not line:
            blanks += 1
            continue
        item = _ITEM.fullmatch(line)
        kind = ("ul" if item.group("ul") else "ol") if item else ""
        if open_list and kind != open_list:
            out.append(f"</{open_list}>" + "\n" * blanks)
            open_list = ""
        blanks = 0
        if item:
            if not open_list:
                out.append(f"<{kind}>")
                open_list = kind
            out.append(f"<li>{_inline(item.group('text'))}</li>")
            continue
        heading = _HEADING.fullmatch(line)
        if heading:
            tag = "h4" if len(heading.group(1)) == 3 else "h5"
            out.append(f"<{tag}>{_inline(heading.group(2))}</{tag}>")
            continue
        out.append(_inline(line) + "\n")
    if open_list:
        out.append(f"</{open_list}>")
    return "".join(out).removesuffix("\n")


def _version(value: str) -> tuple[int, int, int, int, str] | None:
    m = _SEMVER.fullmatch(value.strip())
    if m is None:
        return None
    pre = m.group(4) or ""
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0 if pre else 1, pre)


def version_matches(versions: str, version: str) -> bool:
    """``>=0.12.0,<0.13.1`` and the like (feed schema); anything unreadable: False."""
    mine = _version(version)
    if mine is None:
        return False
    for bound in versions.split(","):
        m = _BOUND.fullmatch(bound.strip())
        other = _version(m.group(2)) if m else None
        if m is None or other is None:
            return False
        op = m.group(1) or "="
        ok = {
            ">=": mine >= other,
            "<=": mine <= other,
            ">": mine > other,
            "<": mine < other,
            "=": mine == other,
        }[op]
        if not ok:
            return False
    return True


def applies(item: Item, *, edition: str, version: str, now: datetime) -> bool:
    return (
        edition in item.editions
        and item.published <= now < item.expires
        and version_matches(item.versions, version)
    )


def _text(texts: Any, lang: str = LANGUAGE) -> str:
    """The GUI language, else English, else the first language of the item (§2)."""
    texts = dict(texts or {})
    return texts.get(lang) or texts.get(LANGUAGE) or (texts[sorted(texts)[0]] if texts else "")


class NewsCard:
    """The card, and the form of its switches (role Admin only, like the Overview)."""

    def __init__(
        self,
        store: Store | None,
        audit: Audit,
        form: Form,
        *,
        news: bool,
        news_count: bool,
        version: str,
        edition: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.store, self.audit, self.form = store, audit, form
        self.configured, self.version, self.edition, self.clock = (
            Switches(news, news_count),
            version,
            edition,
            clock,
        )

    def request_lines(self, count: bool) -> str:
        """Exactly what is sent (§7): the file, then its signature (#203 review N203-1)."""
        common = [
            f"Host: {HOST}",
            f"User-Agent: xomtra/{self.version} ({self.edition})",
            "Accept: application/json",
        ]
        feed = ["GET /v1/feed.json HTTP/1.1", *common]
        if count:
            feed.append("X-Xomtra-Count: 1   (once a day)")
        return "\n".join([*feed, "", "GET /v1/feed.json.minisig HTTP/1.1", *common])

    async def html(self) -> str:
        head = "<h2>News</h2>"
        if not self.configured.news:
            return head + (
                "<p class=muted>Off in the configuration (<code>XOMTRA_NEWS=false</code> or "
                "the add-on option <code>news</code>); nothing is downloaded or sent.</p>"
            )
        if self.store is None:
            return head + "<p class=muted>News need the audit database.</p>"
        try:  # one connection: a hanging database delays the Overview once (N203-4)
            shown = await asyncio.to_thread(self.store.shown)
        except Exception:  # the Overview stays up (ADR 075 §9)
            return head + "<p class=warn>News are not available: the database is not.</p>"
        admin = shown.switches
        on = admin.news
        count = on and admin.news_count and self.configured.news_count
        body = head + (
            "<p>xomtra downloads signed news from news.xomtra.com once a day and sends only "
            "its version and edition; the daily count is anonymous, without any ID.</p>"
            if on
            else "<p class=muted>Off in the admin GUI: nothing is downloaded or sent.</p>"
        )
        if on:
            body += (
                f"<pre><code>{escape(self.request_lines(count))}</code></pre>"
                f"<p class=muted>Last attempt: {fmt(shown.last_attempt_at)}, result "
                f"<code>{e(shown.last_result)}</code>; last verified file: "
                f"{fmt(shown.last_success_at)}, valid until {fmt(shown.expires)}.</p>"
            )
            body += self._items(shown)
        return body + self._form(admin) + (self._check_form() if on else "")

    def _items(self, shown: Shown) -> str:
        now = self.clock()
        if shown.expires is not None and shown.expires <= now:
            return "<p class=muted>The last verified file has expired; no news shown.</p>"
        items = [
            i
            for i in shown.items
            if applies(i, edition=self.edition, version=self.version, now=now)
        ]
        html = ""
        stable = shown.latest.get("stable", "")
        mine, latest = _version(self.version), _version(stable)
        if mine is not None and latest is not None and latest > mine:
            html += f"<p class=warn>xomtra <bdi>{escape(stable)}</bdi> is available.</p>"
        if not items:
            return html + "<p class=muted>No news for this version.</p>"
        lang = current.get().lang
        for item in items:
            cls = " class=bad" if item.severity == "security" else ""
            severity = SEVERITY.get(item.severity, item.severity)
            # The text of the file is in <bdi>: the GUI translation leaves it as it is.
            html += (
                f"<h3{cls}><bdi>{escape(_text(item.title, lang))}</bdi></h3>"
                f"<p class=muted><span>{escape(severity)}</span> · {fmt(item.published)}</p>"
                f"<div class=newsbody><bdi>{render_text(_text(item.body_md, lang))}</bdi></div>"
            )
        return html

    def _form(self, admin: Switches) -> str:
        count_off = not self.configured.news_count
        news = " checked" if admin.news else ""
        count = " checked" if admin.news_count and not count_off else ""
        return (
            f"<form class=filters method=post action='{prefix()}{PATH}'>"
            f"<label><input type=checkbox name=news value=1{news}> News</label>"
            f"<label><input type=checkbox name=news_count value=1{count}"
            f"{' disabled' if count_off else ''}> Anonymous daily count"
            f"{' (off in the configuration)' if count_off else ''}</label>"
            "<button>Save</button></form>"
        )

    @staticmethod
    def _check_form() -> str:
        return (
            f"<form class=filters method=post action='{prefix()}{CHECK_PATH}'>"
            "<button>Check now</button> <span class=muted>at most 4 requests a day, "
            "like the scheduled ones</span></form>"
        )

    async def check_now(
        self,
        request: Request,
        user: dict[str, Any],
        render: Render,
        run: Callable[[], Awaitable[str]] | None,
    ) -> Response:
        """An admin's "check now" through the job of this process, with all its rules
        (switches, audit, daily limit). Without a job (``XOMTRA_NEWS=false``, no
        database) nothing is attempted."""
        if not self.configured.news:
            return await render(
                request,
                user,
                note="<p class=bad>News are off in the configuration.</p>",
                status_code=409,
            )
        if run is None:  # on in the configuration, but no job: no audit database
            return await render(
                request,
                user,
                note="<p class=bad>News need the audit database.</p>",
                status_code=409,  # nothing to attempt in this process, as with false
            )
        try:  # audited before anything can leave
            await self.audit("news_check_now", user)
        except AuditError:
            return await render(request, user, note=NOT_SAVED, status_code=503)
        try:
            result = await run()
        except Exception as err:  # switches, database or audit down (before or after a download)
            with contextlib.suppress(AuditError):
                await self.audit("news_check_now", user, outcome="error", error=type(err).__name__)
            return await render(
                request,
                user,
                note="<p class=bad>Check failed: the database or audit is unavailable.</p>",
                status_code=503,
            )
        return await render(
            request, user, note=f"<p class=ok>Check: <code>{escape(result[:80])}</code></p>"
        )

    async def post(self, request: Request, user: dict[str, Any], render: Render) -> Response:
        form = await self.form(request)
        if not self.configured.news:
            return await render(
                request,
                user,
                note="<p class=bad>News are off in the configuration.</p>",
                status_code=409,
            )
        if self.store is None:
            return await render(
                request,
                user,
                note="<p class=bad>Not saved: news need the audit database.</p>",
                status_code=503,
            )
        count = form.get("news_count") == "1"
        if not self.configured.news_count:  # the disabled box: keep the admin's own choice
            try:
                count = (await asyncio.to_thread(self.store.switches)).news_count
            except Exception:  # nothing stored without knowing it (N203-2)
                return await render(request, user, note=NOT_SAVED, status_code=503)
        wanted = Switches(form.get("news") == "1", count)
        arguments = {"news": wanted.news, "news_count": wanted.news_count}
        not_saved = NOT_SAVED
        try:  # audited before it takes effect: no change without its record
            await self.audit("news_setting", user, arguments=arguments)
        except AuditError:
            return await render(request, user, note=not_saved, status_code=503)
        try:
            await asyncio.to_thread(
                self.store.set_switches, wanted, str(user.get("username") or "admin")
            )
        except Exception as err:  # the database; recorded without content
            with contextlib.suppress(AuditError):
                await self.audit(
                    "news_setting",
                    user,
                    outcome="error",
                    error=type(err).__name__,
                    arguments=arguments,
                )
            return await render(request, user, note=not_saved, status_code=503)
        return RedirectResponse(f"{prefix()}/", status_code=303)
