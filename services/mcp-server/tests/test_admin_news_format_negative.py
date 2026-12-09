"""Independent negative tests of the formatting of news items (ADR 128 v2, narrower
variant B, PR #292): bold, code spans, fenced code blocks, headings, lists and bare
allowlisted addresses; no italic and no ``[label](url)`` (both stay escaped text).
The oracle tracks ADR 128 v2 as chosen by the owner on 2026-12-09 (a proposal until
accepted); if the owner settles on another revision, this file changes with #292.

Written by a different session than the code (ADR 104), from ADR 128 and ADR 075 §5 and
the public function ``xomtra_mcp.admin.news_card.render_text`` and the card
``NewsCard``. The oracle below is written from the ADR, not from the PR's patterns:

- the output holds only the fixed tags of ADR 128 without attributes, and ``<a>`` with
  exactly ``href``, ``target`` and ``rel``, an allowlisted ``href`` and the whole address
  as its text (ADR 075 §5, ADR 128 v2: no label hides the target);
- the whole input is escaped before anything is formatted: markup, entities and quotes
  of the file come out as visible text, inside every construct (bold, italic, code,
  heading, list item, link label);
- nothing is added to the visible text, and only the markup characters of the subset
  (and the address of an allowlisted ``[label](url)``) are taken away;
- the formatted body stays inside its ``<bdi>`` and the GUI translation leaves it alone;
- long or pathological bodies render fast.

Finding N292-1 (crossed bold and italic gave crossed tags) was fixed in the PR; its test
now passes without a marker.
"""

from __future__ import annotations

import asyncio
import html as html_mod
import importlib.util
import json
import random
import re
import sys
import time
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from xomtra_mcp.admin import i18n, view
from xomtra_mcp.admin.news_card import render_text


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec
    assert spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# The card helpers (Store, item, shown, card) of the card's own tests: no database.
ct = _load("_news_card_tests_292", Path(__file__).with_name("test_admin_news_card.py"))

FORMAT = {"strong", "code", "pre", "ul", "ol", "li", "h4", "h5"}  # ADR 128 v2, no attributes
REL = "noopener noreferrer nofollow"
HOSTS = {"xomtra.com", "www.home-assistant.io", "github.com"}
MAX_BODY = 4000  # hacore.news.feed: the longest body a verified file can carry
LANGS = ("cs", "de", "pl", "nl")


def allowed_href(href: str) -> bool:
    """ADR 075 §5: https, one of three hosts (github.com only under /xomtra), no userinfo,
    port, query, percent-encoding, backslash, quotes, dot segments or non-ASCII."""
    if not href.isascii() or any(c in href for c in "%\\@?&'\"<>()` \t\r\n"):
        return False
    parts = urlsplit(href)
    if parts.scheme != "https" or parts.netloc not in HOSTS or parts.query:
        return False
    segments = parts.path.split("/")[1:]
    if any(s.startswith(".") for s in segments) or "" in segments[:-1]:
        return False
    return parts.netloc != "github.com" or (bool(segments) and segments[0] == "xomtra")


class Doc(HTMLParser):
    """Tags, closing tags in order, visible text and anything that is not a tag."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.starts: list[tuple[str, dict[str, str | None]]] = []
        self.events: list[tuple[str, str]] = []
        self.text: list[str] = []
        self.other: list[str] = []
        self.links: list[tuple[str, str]] = []  # (href, visible text of the <a>)
        self._href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.starts.append((tag, dict(attrs)))
        self.events.append(("open", tag))
        if tag == "a":
            self._href = dict(attrs).get("href") or ""
            self.links.append((self._href, ""))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.starts.append((tag, dict(attrs)))
        self.other.append(f"<{tag}/>")

    def handle_endtag(self, tag: str) -> None:
        self.events.append(("close", tag))
        if tag == "a":
            self._href = None

    def handle_data(self, data: str) -> None:
        self.text.append(data)
        if self._href is not None:
            href, label = self.links[-1]
            self.links[-1] = (href, label + data)

    def handle_comment(self, data: str) -> None:
        self.other.append(f"<!--{data}-->")

    def handle_decl(self, decl: str) -> None:
        self.other.append(decl)

    def handle_pi(self, data: str) -> None:
        self.other.append(data)

    def unknown_decl(self, data: str) -> None:
        self.other.append(data)


def doc(html: str) -> Doc:
    d = Doc()
    d.feed(html)
    d.close()
    return d


_GENERATED = re.compile(
    r'<a href="[^"<>]*" target="_blank" rel="noopener noreferrer nofollow">'
    r"|</?(?:strong|code|pre|ul|ol|li|h4|h5|a)>"
)


def check(text: str) -> tuple[str, Doc]:
    """The oracle of ADR 128 / ADR 075 §5 for one body; returns the HTML and its parse."""
    out = render_text(text)
    d = doc(out)
    assert not d.other, (text, out)
    for tag, attrs in d.starts:
        if tag in FORMAT:
            assert attrs == {}, (text, out)
            continue
        assert tag == "a", (text, out)
        assert set(attrs) == {"href", "target", "rel"}, (text, out)
        assert attrs["target"] == "_blank", (text, out)
        assert attrs["rel"] == REL, (text, out)
        assert allowed_href(attrs["href"] or ""), (text, out)
    # ADR 128 v2: the text of a link is always its whole address, never a label
    for href, label in d.links:
        assert label == href, (text, out)
    # every closing tag is one of the allowed ones and closes an open tag
    opened = Counter[str]()
    for kind, tag in d.events:
        assert tag in FORMAT or tag == "a", (text, out)
        opened[tag] += 1 if kind == "open" else -1
        assert opened[tag] >= 0, (text, out)
    assert not +opened, (text, out)
    # without the exact tags the renderer may write, no "<", ">" or quote is left: the
    # markup and quotes of the file reach the HTML only escaped
    rest_html = _GENERATED.sub("", out)
    assert not set(rest_html) & set("<>\"'"), (text, out)
    shown = "".join(d.text)
    rest = iter(text)
    assert all(c in rest for c in shown), (text, out)  # nothing added, order kept
    return out, d


_LINE_MARK = re.compile(r"(?m)^(?:[-*]|\d{1,3}\.|#{3,4}) +(?=\S)")


def marks_off(text: str, *, lines: bool = False) -> str:
    """Without bold and code marks and line breaks (and, for the input, list and heading
    marks at a line start, which a list or heading consumes): what must stay of a text
    whatever the subset did. Every other character, ``_`` (no italic), the brackets and
    label of a ``[label](url)``, spaces, digits and dots included, is compared in place."""
    return re.sub(r"[*`\n]", "", _input_lines(text) if lines else text)


_FENCE_LINE = re.compile(r"```[A-Za-z0-9_-]{0,20}")  # ADR 128 v2: optional language name


def _input_lines(text: str) -> str:
    """The input as the subset consumes it: a closed fenced block loses its fence lines
    and keeps its content as it is; other lines lose a list or heading mark."""
    rows, out, i = text.split("\n"), [], 0
    while i < len(rows):
        if _FENCE_LINE.fullmatch(rows[i]) and "```" in rows[i + 1 :]:
            end = rows.index("```", i + 1)
            out.extend(rows[i + 1 : end])
            i = end + 1
            continue
        out.append(_LINE_MARK.sub("", rows[i]))
        i += 1
    return "\n".join(out)


def assert_only_markup_removed(text: str, d: Doc) -> None:
    """Only the marks of the subset disappear, in place; nothing hides behind a link."""
    assert marks_off("".join(d.text)) == marks_off(text, lines=True), (text, d.text)


# --- 1. escaping comes first, in every construct --------------------------------------

PAYLOADS = [
    "<script>alert(1)</script>",
    '"><img src=x onerror=alert(1)>',
    "'><svg/onload=alert(1)>",
    "<a href=javascript:alert(1)>x</a>",
    "<h4 onclick=alert(1)>",
    "</bdi></div><script>x</script>",
    "<!-- c --><![CDATA[x]]><?pi?>",
    "&lt;script&gt;",
    "&#60;img src=x onerror=alert(1)&#62;",
    "&#x3C;b&#x3E;",
    "&amp;lt;",
    "&quot; onmouseover=&quot;x",
    "\u202e<b>\u202c",
]
WRAPS = [
    "**{}**",
    "*{}*",
    "_{}_",
    "`{}`",
    "### {}",
    "#### {}",
    "- {}",
    "1. {}",
    "* **{}**",
    "### **_{}_**",
    "[{}](https://xomtra.com/)",
    "```\n{}\n```",
    "```sh\n{}\n```",
    "- **`{}`**",
]


@pytest.mark.parametrize("wrap", WRAPS)
@pytest.mark.parametrize("payload", PAYLOADS)
def test_the_payload_is_escaped_inside_every_construct(wrap: str, payload: str) -> None:
    """ADR 128: the whole text is escaped before the fixed tags are put around pieces of
    it, so the payload comes out as visible text, character for character."""
    text = wrap.format(payload)
    out, d = check(text)
    assert payload in "".join(d.text), (text, out)  # entities are not decoded either
    assert "<script" not in out
    assert "<img" not in out
    assert "<svg" not in out
    assert "</bdi" not in out
    assert "</div" not in out


def test_entities_of_the_file_are_never_decoded_into_markup() -> None:
    """``&#42;`` is not a star and ``&#x6a;avascript:`` not a scheme: an entity in the
    file is escaped itself (``&amp;#42;``) before any pattern sees the text."""
    for text in [
        "&#42;&#42;bold&#42;&#42;",
        "&#95;it&#95;",
        "&#96;code&#96;",
        "&#35;&#35;&#35; head",
        "&#45; item",
        "[x](&#x6a;avascript:alert(1))",
        "[x](https&#58;//xomtra.com/)",
        "&#91;x&#93;(https://xomtra.com/)",
    ]:
        out, d = check(text)
        assert not [t for t, _ in d.starts if t in FORMAT], (text, out)
        assert "".join(d.text) == text, (text, out)


# --- 2. links: [label](url) and bare addresses -----------------------------------------

HOSTILE_TARGETS = [
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)",
    " javascript:alert(1)",
    "data:text/html;base64,PHNjcmlwdD4=",
    "vbscript:msgbox(1)",
    "//evil.example/",
    "http://xomtra.com/",
    "HTTPS://xomtra.com/",
    "https://xomtra.com.evil.example/",
    "https://xomtra.com@evil.example/",
    "https://evil.example/#https://xomtra.com/",
    "https://xomtra.com:443/",
    "https://xomtra.com/%2e%2e/evil",
    "https://xomtra.com/../evil",
    "https://xomtra.com/a?x=1",
    "https://xomtra.com\\evil.example/",
    "https://github.com/xomtrax/",
    "https://github.com/evil/xomtra",
    "https://xomtra.\u0441om/",
    'https://xomtra.com/" onmouseover="alert(1)',
    "https://xomtra.com/' onmouseover='alert(1)",
    "https://xomtra.com/\nx",
    'https://xomtra.com/ "title"',
    "https://xomtra.com/<script>",
    "https://xomtra.com/&quot;onmouseover=alert(1)",
]


@pytest.mark.parametrize("target", HOSTILE_TARGETS)
def test_a_bracket_link_to_a_foreign_target_stays_text(target: str) -> None:
    """``[label](url)`` with an address outside the allowlist is no link; an allowlisted
    address that happens to be a prefix may link itself, but only to itself."""
    text = f"[click here](<{target}>) [click here]({target}) **[b]({target})**"
    out, d = check(text)
    for tag, attrs in d.starts:
        if tag == "a":
            assert (attrs["href"] or "\0") in target, (text, out)
    assert "javascript" not in "".join(attrs.get("href") or "" for _, attrs in d.starts).lower()


@pytest.mark.parametrize(
    "text",
    [
        "[[x](https://xomtra.com/)](javascript:alert(1))",
        "[x](https://xomtra.com/)(javascript:alert(1))",
        "[x](javascript:alert(1))(https://xomtra.com/)",
        "[x]([y](https://xomtra.com/))",
        "[<img src=x onerror=alert(1)>](https://xomtra.com/)",
        '[" onmouseover="alert(1)](https://xomtra.com/)',
        "[`x`](https://xomtra.com/)",
        "[**x**](https://xomtra.com/)",
        "![x](https://xomtra.com/pixel.png)",
        "!![x](https://xomtra.com/pixel.png)",
        "[x](https://xomtra.com/)**",
        "**[x](https://xomtra.com/)**",
        "*[x](https://xomtra.com/)*",
        "`[x](https://xomtra.com/)`",
        "[x\ny](https://xomtra.com/)",
        "[x](https://xomtra.com/\n)",
        "[" + "a" * 5000 + "](https://xomtra.com/)",
        "[x](https://xomtra.com/" + "a/" * 400 + ")",
    ],
)
def test_nested_or_crafted_links_never_leave_the_allowlist(text: str) -> None:
    out, d = check(text)
    assert_only_markup_removed(text, d)
    for tag, attrs in d.starts:
        if tag == "a":
            assert (attrs["href"] or "\0") in text, (text, out)


def test_an_image_is_never_an_image() -> None:
    """ADR 128: ``![…](…)`` stays text; no ``<img>`` and no tracking pixel."""
    out, d = check("![pixel](https://xomtra.com/p.png) ![x](https://evil.example/p.png)")
    assert all(tag != "img" for tag, _ in d.starts), out


# --- 3. code spans, unclosed and nested markers ----------------------------------------


@pytest.mark.parametrize(
    "inner",
    [
        "**bold** _it_ *it*",
        "[x](https://xomtra.com/)",
        "https://xomtra.com/",
        "### head",
        "<b>x</b>",
        "&lt;",
    ],
)
def test_nothing_inside_a_code_span_is_formatted(inner: str) -> None:
    text = f"`{inner}`"
    out, d = check(text)
    assert [t for t, _ in d.starts] == ["code"], (text, out)
    assert "".join(d.text) == inner


@pytest.mark.parametrize(
    "text",
    [
        "**open",
        "open**",
        "*open",
        "_open",
        "`open",
        "**a *b",
        "** a**",
        "**a **",
        "[x](https://xomtra.com/",
        "[x(https://xomtra.com/)",
        "###",
        "### ",
        "-",
        "- ",
        "1.",
        "1000. x",
        "##### x",
        "#x",
    ],
)
def test_an_unclosed_or_empty_marker_stays_text(text: str) -> None:
    out, d = check(text)
    assert not [t for t, _ in d.starts if t in FORMAT], (text, out)


# the first seven are properly nested; the rest cross bold and italic (N292-1)
NESTED = [
    "*a **b** c*",
    "***a***",
    "**a _b_ c**",
    "_a **b** c_",
    "**a `b` c**",
    "### **a** _b_ `c`",
    "- **a**\n- _b_\n1. `c`",
    "*a **b* c**",
    "**a *b** c*",
    "- **a _b**\n- c_",
    "**a _b** c_",
    "_a **b_ c**",
    "**a _b c** d_",
    "### **a _b** c_",
]


def tag_stack_ok(out: str) -> bool:
    stack: list[str] = []
    for kind, tag in doc(out).events:
        if kind == "open":
            stack.append(tag)
        elif not stack or stack.pop() != tag:
            return False
    return not stack


@pytest.mark.parametrize("text", NESTED[:7])
def test_properly_nested_markers_give_well_nested_tags(text: str) -> None:
    out, d = check(text)
    assert tag_stack_ok(out), (text, out)
    assert_only_markup_removed(text, d)


@pytest.mark.parametrize("text", NESTED[7:])
def test_crossing_markers_never_give_crossed_tags(text: str) -> None:
    """N292-1, fixed in 6b31d33: crossing bold and italic stay well nested (or text)."""
    out, d = check(text)
    assert_only_markup_removed(text, d)
    assert tag_stack_ok(out), (text, out)


POSITIVE = [
    ("**b**", ["strong"], "b"),
    ("**`c` https://xomtra.com/**", ["strong", "code", "a"], "c https://xomtra.com/"),
    ("```sh\nrm *.bak* **x**\n```", ["pre", "code"], "rm *.bak* **x**"),
    ("***x***", ["strong"], "*x*"),  # since 6b31d33 em never spans the inner tag
    ("`c`", ["code"], "c"),
    ("### H", ["h4"], "H"),
    ("#### H", ["h5"], "H"),
    ("- a\n- b", ["ul", "li", "li"], "ab"),
    ("1. a\n2. b", ["ol", "li", "li"], "ab"),
    ("- **a** `c`", ["ul", "li", "strong", "code"], "a c"),
    ("- a\n\n- b", ["ul", "li", "li"], "ab"),  # a blank line keeps the list open (B-S3)
    ("### H **b**", ["h4", "strong"], "H b"),
    ("text 1.5 - a.b 3", [], "text 1.5 - a.b 3"),
]


@pytest.mark.parametrize(("text", "tags", "shown"), POSITIVE)
def test_the_subset_is_actually_produced(text: str, tags: list[str], shown: str) -> None:
    """Positive control of the oracle: well-formed marks give exactly the tags of ADR 128
    and the visible text keeps every non-mark character (digits, dots, hyphens)."""
    out, d = check(text)
    assert [t for t, _ in d.starts] == tags, (text, out)
    assert "".join(d.text) == shown, (text, out)
    assert_only_markup_removed(text, d)


def test_the_oracle_catches_a_dropped_prose_character() -> None:
    """The position-based check fails when a digit, dot or space of the prose vanishes."""
    d = doc("text 15 - ab 3")
    with pytest.raises(AssertionError):
        assert_only_markup_removed("text 1.5 - a.b 3", d)


NOT_FORMATTED = [
    "*i* and _j_",
    "rm *.bak* and ls _tmp_",
    "- **a** _b_ `c`",
    "### _x_ *y*",
    "***x***",
    "__x__",
    "[x](https://xomtra.com/)",
    "[https://evil.example/](https://xomtra.com/)",
    "### [x](https://xomtra.com/security)",
    "**[x](https://github.com/xomtra/xomtra)**",
    "- [label](https://www.home-assistant.io/)",
    "![x](https://xomtra.com/p.png)",
]


@pytest.mark.parametrize("text", NOT_FORMATTED)
def test_italic_and_labels_stay_escaped_text(text: str) -> None:
    """ADR 128 v2: no ``<em>`` ever, and ``[label](url)`` stays text with the whole
    allowlisted address as the link; the label never stands in for the target."""
    out, d = check(text)
    assert "<em>" not in out
    assert all(tag != "em" for tag, _ in d.starts), (text, out)
    assert_only_markup_removed(text, d)  # "_", "[", "]", "(", ")" and labels stay
    for href, label in d.links:
        assert label == href, (text, out)
    if "](" in text:
        assert "](" in "".join(d.text), (text, out)


FENCES = [
    "```\n<script>alert(1)</script>\n```",
    "```sh\n</code></pre><img src=x onerror=alert(1)>\n```",
    "```\n**b** `c` https://xomtra.com/ ### h\n- li\n```",
    "```\n```\n```",
    "```<script>\nx\n```",
    '```" onclick="x\nx\n```',
    "```" + "a" * 30 + "\nx\n```",
    "```\nunclosed <b>",
    "- a\n```\ncode\n```\n- b",
    "``` sh\nx\n```",
    "````\nx\n````",
    "x ```\ny\n```",
    "```\n\x00<b>\x00\n```",
]


@pytest.mark.parametrize("text", FENCES)
def test_fenced_blocks_never_carry_markup(text: str) -> None:
    """A fenced block is ``<pre><code>`` around escaped text and nothing inside it is
    formatted; a fence line with anything else than a short language name, or an
    unclosed fence, stays text."""
    out, d = check(text)
    assert tag_stack_ok(out), (text, out)
    for block in re.findall(r"<pre><code>(.*?)</code></pre>", out, re.DOTALL):
        assert "<" not in block, (text, out)
        assert ">" not in block, (text, out)
    starts = [t for t, _ in d.starts]
    if "pre" in starts:
        assert starts[starts.index("pre") + 1] == "code", (text, out)


@pytest.mark.parametrize(
    "text",
    [
        "```\nunclosed <b>",
        "```sh\nx\n``",
        "```\nx\n```sh",
        "```\nx\n ```",
        "```<script>\nx\n```<script>",
        "``` sh\nx\n``` sh",
        "```" + "a" * 21 + "\nx\n```" + "a" * 21,
        "x ```\ny\nz ```",
        "```<script>\nx\n```",
        "``` sh\nx\n```",
        '```" onclick="x\nx\n```',
        "```" + "a" * 21 + "\nx\n```",
    ],
)
def test_an_unclosed_or_malformed_fence_stays_text(text: str) -> None:
    """No closing line of exactly three backticks, or an opening line with anything else
    than a short language name: no ``<pre>`` at all, the fence characters stay visible
    except a pair that forms a code span."""
    out, d = check(text)
    assert "<pre" not in out, (text, out)
    assert all(tag != "pre" for tag, _ in d.starts), (text, out)


def test_nul_never_becomes_a_placeholder() -> None:
    """The renderer holds code and links aside behind NUL markers; a NUL in the text
    (the feed refuses control characters, a fault there must not matter) never makes
    one placeholder pull in another piece of HTML."""
    for text in [
        "\x000\x00 `<b>`",
        "**\x000\x00** https://xomtra.com/",
        "`a` \x000\x00 \x001\x00 https://xomtra.com/x",
        "- \x000\x00 `c`",
        "### \x000\x00",
    ]:
        out, d = check(text)
        # a line with a NUL is escaped as a whole: no code span, link or bold on it, and
        # its visible text is the line itself (only a list or heading mark consumed)
        assert [t for t, _ in d.starts if t not in {"ul", "li", "h4"}] == [], (text, out)
        assert "".join(d.text) == _LINE_MARK.sub("", text), (text, out)


# --- 4. the card: the body stays in its box, the title is never formatted -------------


def card_html(**kw: Any) -> str:
    html: str = asyncio.run(ct.card(ct.Store(shown=ct.shown(ct.item(**kw)))).html())
    return html


def test_the_title_is_never_formatted() -> None:
    """ADR 128 formats the body only; the title stays escaped text."""
    title = "**t** _i_ `c` [x](https://xomtra.com/) <b>"
    html = card_html(title={"en": title}, body_md={"en": "b"})
    h3 = html.split("<h3", 1)[1].split("</h3>", 1)[0]
    d = doc("<h3" + h3 + "</h3>")
    assert [t for t, _ in d.starts] == ["h3", "bdi"], h3
    assert "".join(d.text) == title


BREAKOUT = (
    "</bdi></div><div class=newsbody><script>x</script>\n"
    "### </h4><script>x</script>\n"
    "- </li></ul><img src=x onerror=alert(1)>\n"
    "**</strong><iframe src=https://xomtra.com/>**\n"
    "`</code><style>*{display:none}</style>`\n"
    "[</a><a href=javascript:alert(1)>](https://xomtra.com/)"
)


def test_a_hostile_body_stays_inside_its_box_on_the_card() -> None:
    html = card_html(body_md={"en": BREAKOUT})
    start = html.index("<div class=newsbody><bdi>") + len("<div class=newsbody><bdi>")
    end = html.index("</bdi></div>", start)
    body = html[start:end]
    assert body == render_text(BREAKOUT)
    assert tag_stack_ok(body), body
    check(BREAKOUT)
    assert html.count("<div class=newsbody>") == 1
    for bad in ("<script", "<img", "<iframe", "<style"):
        assert bad not in html.lower(), bad
    hrefs = [a.get("href") or "" for t, a in doc(html).starts if t == "a"]
    assert hrefs, html
    assert set(hrefs) == {"https://xomtra.com/"}, hrefs


# --- 5. the GUI translation never touches a formatted body ------------------------------


def _catalog_words(lang: str) -> list[str]:
    data = json.loads(i18n.CATALOG.read_text(encoding="utf-8"))["text"][lang]
    return sorted(data)[:40]


@pytest.mark.parametrize("lang", LANGS)
def test_the_translation_leaves_every_construct_alone(lang: str) -> None:
    """ADR 128 question 1: the new tags (``<code>`` among them, a skip tag of the
    translation) nest inside ``<bdi>``; the depth must stay above zero to its end."""
    words = _catalog_words(lang)
    lines = []
    for i, w in enumerate(words):
        wrap = WRAPS[i % len(WRAPS)]
        lines.append(wrap.format(w))
        lines.append(w)  # plain text after a code span, a list or a heading
    body = "\n".join(lines)
    token = view.current.set(view.View(lang=lang))
    try:
        page = card_html(body_md={"en": body, lang: body})
    finally:
        view.current.reset(token)
    box = page[page.index("<div class=newsbody>") : page.index("</bdi></div>") + 12]
    out = i18n.translate(page, lang)
    assert box in out
    assert i18n.translate(box, lang) == box
    # positive control: the translation is active on the same page outside the box
    save = json.loads(i18n.CATALOG.read_text(encoding="utf-8"))["text"][lang]["Save"]
    assert "<button>Save</button>" in page
    assert f"<button>{save}</button>" in out
    assert f"<button>{save}</button>" not in page
    # and the catalog words of the body would be translated if the box were not skipped
    bare = box.replace("<bdi>", "").replace("</bdi>", "")
    assert i18n.translate(bare, lang) != bare


# --- 6. random mixtures and long bodies -------------------------------------------------

PIECES = [
    "**", "*", "_", "__", "`", "``", "[", "]", "(", ")", "](", "![", "#", "### ", "#### ",
    "\n", "\n- ", "\n* ", "\n1. ", "\n\n", " ", "a", "b c", "<", ">", "&", "&lt;", "&#42;",
    '"', "'", "</bdi>", "<script>", " onerror=", "javascript:", "https://", "xomtra.com",
    "https://xomtra.com/", "https://github.com/xomtra/x", "https://evil.example/",
    "https://xomtra.com/a b", "[x](https://xomtra.com/)", "[y](javascript:alert(1))",
    "\u202e", "\u00a0", "\r", "```", "\n```\n", "\n```sh\n", "\x00", "\x000\x00",
]  # fmt: skip


def test_random_mixtures_keep_the_oracle() -> None:
    rnd = random.Random(292)  # noqa: S311 - reproducible test data
    for _ in range(4000):
        text = "".join(rnd.choice(PIECES) for _ in range(rnd.randint(1, 40)))
        _, d = check(text)
        assert_only_markup_removed(text, d)


@pytest.mark.parametrize("lang", LANGS)
def test_random_mixtures_survive_the_translation(lang: str) -> None:
    control = "<div class=newsbody>Save</div>"
    assert i18n.translate(control, lang) != control  # the translator is active
    rnd = random.Random(1292)  # noqa: S311 - reproducible test data
    words = _catalog_words(lang)
    for _ in range(500):
        text = "".join(rnd.choice([*PIECES, *words]) for _ in range(rnd.randint(1, 30)))
        box = f"<div class=newsbody><bdi>{render_text(text)}</bdi></div>"
        assert i18n.translate(box, lang) == box, text


LONG = [
    "**a" * 1400,
    "*a " * 1400,
    "_a " * 1400,
    "`" * MAX_BODY,
    "[" * MAX_BODY,
    "[a" * 2000,
    "- a\n" * 1000,
    "1. a\n- b\n" * 400,
    "### " * 1000,
    "https://xomtra.com" + "/a" * 1990,
    "https://github.com/xomtra" + "/a." * 1300,
    "**_`[](https://xomtra.com/)" * 150,
    "*" * 1999 + "a" + "*" * 2000,
    ("[" + "a" * 199 + "](https://") * 18,
]


@pytest.mark.parametrize("text", LONG, ids=range(len(LONG)))
def test_long_hostile_bodies_render_fast_and_stay_safe(text: str) -> None:
    """The longest body a verified file carries, and 50 times that: no backtracking
    blow-up. Linear rendering takes well under 0.2 s here; a quadratic one takes
    minutes, so the generous bound does not depend on the speed of the runner."""
    check(text[:MAX_BODY])
    started = time.perf_counter()
    render_text(text * 50)
    assert time.perf_counter() - started < 10.0


def test_the_visible_text_of_plain_prose_is_the_input() -> None:
    """Without any marker of the subset nothing changes but the escaping."""
    text = 'He said "<b>5 > 3 & 2 < 4</b>" - it\'s fine; a*b, snake_case, x_y.'
    out, d = check(text)
    assert "".join(d.text) == text
    assert out == html_mod.escape(text)
