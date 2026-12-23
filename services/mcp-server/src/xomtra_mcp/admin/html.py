"""Minimal server-side HTML (no template engine, everything escaped)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime
from html import escape
from pathlib import Path
from typing import Any

from xomtra_mcp import __version__
from xomtra_mcp.admin import i18n, view

# Colours, type and components follow the xomtra.com web (graphite, indigo accent,
# amber signal, Geist / Geist Mono). Dark by default like the web; the light variant
# only when Home Assistant is in light mode (ui.js sets data-theme).
DARK = {
    "bg": "#0b0c0f",
    "surface": "#121419",
    "raise": "#181b21",
    "line": "#252932",
    "ink": "#eceef3",
    "muted": "#959cab",
    "accent": "#7d8bff",
    "signal": "#ffb547",
    "ok": "#5fd4a0",
    "warn": "#ffb547",
    "bad": "#ff7a6b",
}
LIGHT = {
    "bg": "#f5f6f8",
    "surface": "#ffffff",
    "raise": "#eceef3",
    "line": "#dfe2e8",
    "ink": "#0b0c0f",
    "muted": "#5b6273",
    "accent": "#4c58d6",
    "signal": "#a4600a",
    "ok": "#12805a",
    "warn": "#a15c07",
    "bad": "#c0362c",
}


def _tokens(palette: dict[str, str], scheme: str) -> str:
    return "".join(f"--{k}:{v};" for k, v in palette.items()) + f"color-scheme:{scheme};"


CSS = (
    """
@font-face { font-family:"Geist"; src:url("fonts/Geist-Variable.woff2") format("woff2");
  font-weight:100 900; font-display:swap; }
@font-face { font-family:"Geist Mono"; src:url("fonts/GeistMono-Variable.woff2")
  format("woff2"); font-weight:100 900; font-display:swap; }
:root { --sans:"Geist","Segoe UI",system-ui,sans-serif;
  --mono:"Geist Mono",ui-monospace,Menlo,monospace; """
    + _tokens(DARK, "dark")
    + "}\n:root[data-theme=light] { "
    + _tokens(LIGHT, "light")
    + "}\n"
    + """
* { box-sizing:border-box; }
html { background:var(--bg); }
body { margin:0; font:400 15px/1.55 var(--sans); color:var(--ink); background:var(--bg);
  -webkit-font-smoothing:antialiased; }
a { color:var(--accent); text-underline-offset:2px; }
a:focus-visible, button:focus-visible, input:focus-visible, select:focus-visible,
summary:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
header { position:sticky; top:0; z-index:5; display:flex; gap:6px 18px; align-items:center;
  flex-wrap:wrap; padding:10px 20px; border-bottom:1px solid var(--line);
  background:color-mix(in srgb, var(--bg) 88%, transparent); backdrop-filter:blur(10px); }
.brand { display:flex; align-items:center; gap:9px; margin-right:10px; color:var(--ink);
  text-decoration:none; }
.brand svg { width:26px; height:26px; flex:none; }
.brand b { font:600 19px/1 var(--sans); letter-spacing:-.045em; }
.brand small { font:500 10.5px/1 var(--mono); letter-spacing:.08em; text-transform:uppercase;
  color:var(--muted); border:1px solid var(--line); border-radius:99px; padding:4px 7px; }
nav { display:flex; gap:2px 4px; flex-wrap:wrap; }
nav a { color:var(--muted); text-decoration:none; font-size:14px; padding:5px 9px;
  border-radius:7px; }
nav a:hover { color:var(--ink); }
nav a[aria-current=page] { color:var(--ink); background:var(--raise); }
nav.tabs { gap:2px; border-bottom:1px solid var(--line); margin:-4px 0 22px; }
nav.tabs a { padding:8px 12px; border-radius:0; border-bottom:2px solid transparent;
  margin-bottom:-1px; }
nav.tabs a[aria-current=page] { background:none; border-bottom-color:var(--accent); }
header form, header .who { margin-left:auto; display:flex; gap:10px; align-items:center;
  font:400 12.5px/1 var(--mono); }
main { padding:28px 20px 56px; max-width:1300px; margin:0 auto; }
footer { max-width:1300px; margin:0 auto; padding:14px 20px 28px; border-top:1px solid var(--line);
  color:var(--muted); font-size:13px; }
footer a { color:var(--muted); text-decoration:none; } footer a:hover { color:var(--ink); }
footer code { font:500 12px var(--mono); }
h1 { font:600 clamp(24px,3vw,30px)/1.1 var(--sans); letter-spacing:-.035em; margin:0 0 18px; }
h2 { font:500 12px/1 var(--mono); letter-spacing:.1em; text-transform:uppercase;
  color:var(--accent); margin:34px 0 12px; }
p { margin:0 0 12px; }
.cards { display:grid; grid-template-columns:repeat(auto-fit, minmax(160px, 1fr)); gap:12px; }
.card { background:var(--surface); border:1px solid var(--line); border-radius:12px;
  padding:12px 14px; }
.card .muted { font:500 11px/1.3 var(--mono); letter-spacing:.07em; text-transform:uppercase; }
.card .v { font:600 16px/1.35 var(--sans); margin-top:6px; font-variant-numeric:tabular-nums;
  letter-spacing:-.01em; overflow-wrap:break-word; }
.muted { color:var(--muted); }
.ok { color:var(--ok); } .bad { color:var(--bad); } .warn { color:var(--warn); }
p.ok, p.bad, p.warn { color:var(--ink); background:var(--surface); border:1px solid var(--line);
  border-left:3px solid var(--c); border-radius:8px; padding:10px 14px; }
p.ok { --c:var(--ok); } p.bad { --c:var(--bad); } p.warn { --c:var(--warn); }
p .more { display:block; margin-top:8px; color:var(--muted); }
p.loud { border-color:var(--c); border-left-width:5px; font-weight:500; padding:14px 18px; }
p.loud .more { font-weight:400; }
.scroll + p, .scroll + h2 + p { margin-top:14px; }
.scroll { overflow-x:auto; background:var(--surface); border:1px solid var(--line);
  border-radius:12px; }
table { border-collapse:collapse; width:100%; font-size:13.5px; }
th, td { text-align:left; padding:9px 12px; border-bottom:1px solid var(--line);
  vertical-align:top; }
tr:last-child td { border-bottom:0; }
tr:hover td { background:color-mix(in srgb, var(--raise) 55%, transparent); }
th { position:sticky; top:0; background:var(--surface); color:var(--muted);
  font:500 11px/1.3 var(--mono); letter-spacing:.07em; text-transform:uppercase; }
th.num { text-align:right; }
td.num { text-align:right; font-family:var(--mono); font-size:12.5px;
  font-variant-numeric:tabular-nums; }
code, pre, input.token { font-family:var(--mono); }
code { font-size:12.5px; color:var(--signal); }
input, select, button, textarea { font:inherit; font-size:14px; padding:7px 10px;
  border:1px solid var(--line); border-radius:8px; background:var(--surface); color:var(--ink); }
input[type=checkbox] { accent-color:var(--accent); padding:0; }
button { cursor:pointer; font-weight:500; background:var(--ink); color:var(--bg);
  border-color:var(--ink); }
button:hover { opacity:.88; }
a.button { display:inline-block; padding:7px 14px; border-radius:8px; font-weight:500;
  background:var(--ink); color:var(--bg); text-decoration:none; }
a.button:hover { opacity:.88; }
button.danger { background:var(--bad); border-color:var(--bad); color:var(--bg); }
button[value=reset], button[value=preview] { background:var(--surface);
  color:var(--ink); border-color:var(--line); }
button.secondary { background:var(--surface); color:var(--ink); border-color:var(--line); }
label.choice { display:flex; margin:14px 0 2px; }
.via { display:grid; grid-template-columns:repeat(auto-fit, minmax(260px, 1fr));
  gap:12px; margin-bottom:16px; }
.via a { display:block; background:var(--surface); border:1px solid var(--line);
  border-radius:12px; padding:14px 16px; color:var(--ink); text-decoration:none; }
.via a[aria-current] { border-color:var(--accent); box-shadow:0 0 0 1px var(--accent); }
.pending { border:1px solid var(--accent); border-radius:12px; padding:4px 16px;
  margin-bottom:16px; }
.pending .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center;
  margin-bottom:12px; }
.pending .row form { margin:0; }
form.filters { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-bottom:14px; }
form.filters.row { flex-wrap:nowrap; margin-bottom:0; white-space:nowrap; }
p.filters { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
.rolecards { display:grid; grid-template-columns:repeat(auto-fit, minmax(280px, 1fr));
  gap:12px; flex-basis:100%; }
label.rolecard { display:flex; flex-direction:column; align-items:stretch; gap:8px;
  background:var(--surface); border:1px solid var(--line); border-radius:12px;
  padding:14px 16px; cursor:pointer; }
label.rolecard:has(input:checked) { border-color:var(--accent);
  box-shadow:0 0 0 1px var(--accent); }
.rolecard .rolehead { display:flex; gap:8px; align-items:center; }
.rolecard ul { margin:0; } .rolecard p { margin:0; }
label { display:inline-flex; gap:6px; align-items:center; }
pre { background:var(--surface); border:1px solid var(--line); border-radius:10px;
  padding:12px 14px; overflow-x:auto; font-size:12.5px; }
pre code { color:inherit; }
textarea.set { width:100%; min-height:420px; font-family:var(--mono); font-size:12.5px;
  line-height:1.5; resize:vertical; }
textarea.import { min-height:120px; }
form.set { display:grid; gap:10px; margin-bottom:14px; }
form.set input[name=description] { width:100%; }
pre.set { white-space:pre-wrap; }
.newsbody { white-space:pre-wrap; overflow-wrap:anywhere; margin:4px 0 12px; }
.newsbody ul, .newsbody ol { margin:4px 0; padding-left:22px; white-space:normal; }
.newsbody h4, .newsbody h5 { margin:8px 0 2px; }
.badge { font:500 11px/1 var(--mono); letter-spacing:.07em; text-transform:uppercase;
  padding:4px 7px; border-radius:6px; background:var(--accent); color:var(--bg); }
input.token { max-width:100%; width:100%; color:var(--signal); }
details { border-top:1px solid var(--line); border-bottom:1px solid var(--line);
  padding-block:10px; margin-bottom:12px; }
summary { cursor:pointer; font-weight:500; }
ol, ul { padding-left:22px; }
li { margin-bottom:4px; }
[data-tip] { cursor:help; text-underline-offset:3px;
  text-decoration:underline dotted color-mix(in srgb, var(--muted) 60%, transparent); }
.tip { position:fixed; z-index:20; max-width:320px; padding:9px 12px; border-radius:9px;
  background:var(--raise); color:var(--ink); border:1px solid var(--line);
  font:400 13px/1.45 var(--sans); letter-spacing:0; text-transform:none;
  box-shadow:0 12px 30px -12px rgba(0,0,0,.5); pointer-events:none; }
figure.flow { margin:0 0 18px; background:var(--surface); border:1px solid var(--line);
  border-radius:12px; padding:16px; }
figure.flow svg { display:block; width:100%; height:auto; }
figure.flow .tall { display:none; max-width:360px; margin:0 auto; }
figure.flow figcaption { color:var(--muted); font-size:13.5px; margin-top:10px; }
.flow .box { fill:var(--bg); stroke:var(--line); stroke-width:1.5; }
.flow .box.us { stroke:var(--accent); }
.flow .t { fill:var(--ink); font:600 17px var(--sans); letter-spacing:-.02em; }
.flow .s { fill:var(--muted); font:400 12.5px var(--sans); }
.flow .m { fill:var(--signal); font:500 11.5px var(--mono); }
.flow .a { fill:var(--muted); font:500 11.5px var(--mono); letter-spacing:.02em; }
.flow .ln { stroke:var(--muted); stroke-width:1.5; fill:none; }
.flow .ln.req { stroke:var(--accent); }
.flow .ln.ro { stroke-dasharray:5 4; }
.flow .hd { fill:var(--muted); } .flow .hd.req { fill:var(--accent); }
.flow .hot rect { fill:var(--ink); }
.flow .hot text { fill:var(--bg); font:500 13px var(--sans); }
.flow .hot:hover rect { fill:var(--accent); }
.flow .hot:focus-visible { outline:2px solid var(--accent); }
form:target { outline:2px solid var(--accent); outline-offset:6px; border-radius:8px; }
@media (max-width:700px) { figure.flow .wide { display:none; }
  figure.flow .tall { display:block; } }
@media (max-width:700px) { header { position:static; padding-inline:16px; }
  main { padding-inline:16px; }
  header form, header .who { margin-left:0; } }
"""
)

# Explanations of the columns and cards, in the languages of xomtra.com; ui.js shows the
# one of Home Assistant's language on hover or focus, the English one is the fallback.
TIPS: dict[str, dict[str, str]] = json.loads(
    (Path(__file__).parent / "static" / "tips.json").read_text(encoding="utf-8")
)
# Version of the stylesheet and script in their URLs: browsers keep them cached (Cache-
# Control max-age), and after an upgrade the new pages would otherwise get the old CSS.
ASSET_VERSION = hashlib.sha256(
    CSS.encode()
    + b"".join(
        (Path(__file__).parent / "static" / name).read_bytes()
        for name in ("ui.js", "tips.json", "favicon.svg")
    )
).hexdigest()[:12]
# Columns holding a share in [0, 1], shown as a percentage.
PERCENT = frozenset({"numeric_share", "missing_share", "with area"})
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")

# xomtra mark (as on xomtra.com): two time series crossing; the amber dot is where they
# correlate. Colours come from the theme tokens.
MARK = (
    '<svg viewBox="0 0 40 40" aria-hidden="true"><rect x=".5" y=".5" width="39" height="39" '
    'rx="10" fill="var(--surface)" stroke="var(--line)"/><path d="M7 30 C16 30 24 10 33 10" '
    'fill="none" stroke="var(--accent)" stroke-width="4" stroke-linecap="round"/>'
    '<path d="M7 10 C16 10 24 30 33 30" fill="none" stroke="var(--ink)" stroke-width="4" '
    'stroke-linecap="round"/><circle cx="20" cy="20" r="4.2" fill="var(--signal)" '
    'stroke="var(--surface)" stroke-width="2"/></svg>'
)

# The menu (HLD kap. 12): one item per area, in the order of setting xomtra up (Home
# Assistant, who may ask, what they see, keys, how the AI answers), data and audit last.
# An item is (label, tabs); a tab is (path, page title, tab label). The item links to its
# first tab the user may open; a page shows the tabs of its item above its content.
SECTIONS: tuple[tuple[str, tuple[tuple[str, str, str], ...]], ...] = (
    ("Overview", (("/", "Overview", "Overview"),)),
    (
        "Home Assistant",
        (
            ("/ha", "Home Assistant connection", "Connection"),
            ("/instance", "HA instance", "Instance"),
        ),
    ),
    ("Users", (("/users", "Users", "Users"),)),
    (
        "MCP roles",
        (
            ("/roles", "MCP roles", "Roles"),
            ("/roles/xomtra.Reader", "xomtra.Reader", "xomtra.Reader"),
        ),
    ),
    # One page without tabs (ADR 132); the guide for clients and the allowed platforms
    # are linked from it and keep the item highlighted (an empty tab label: no tab).
    (
        "AI assistants",
        (
            ("/tokens", "AI assistants", "AI assistants"),
            ("/connect", "Connect clients", ""),
            ("/platforms", "Allowed platforms", ""),
        ),
    ),
    ("MCP Guardrails", (("/answers", "MCP Guardrails", "MCP Guardrails"),)),
    (
        "Data",
        (
            ("/catalog", "Catalog", "Catalog"),
            ("/drift", "Entity changes", "Entity changes"),
            ("/retention", "Retention", "Retention"),
            ("/analysis", "Analysis parameters", "Analysis parameters"),
        ),
    ),
    ("Audit log", (("/audit", "Audit log", "Audit log"),)),
)


# What every other role sees (ADR 097 B7): its own tokens. The page My token (menu PR 5,
# label security) decides what else they get; until then the menu shows them no more
# than before the reorganisation.
USER_NAV = frozenset({"/tokens"})


# The one item of every other role: its own assistants (the page AI assistants).
OTHER_ROLES_ITEM = "My assistants"


def _visible(path: str, v: view.View) -> bool:
    """Users exist only with own sign-in (Docker, HA or Entra); other roles see only
    USER_NAV. The routes check the role themselves, this only hides the links."""
    return (v.access or path != "/users") and (v.admin or path in USER_NAV)


def _section(title: str) -> tuple[str, tuple[tuple[str, str, str], ...]] | None:
    return next((s for s in SECTIONS if any(t[1] == title for t in s[1])), None)


def e(value: Any) -> str:
    if value is None:
        return '<span class="muted">-</span>'
    if isinstance(value, float):
        return escape(f"{value:.4g}")
    if isinstance(value, (list, tuple)):
        return escape(", ".join(str(v) for v in value))
    return escape(str(value))


def _out(href: str, label: str) -> str:
    """A link out of the GUI: a new tab (not inside the Home Assistant panel) and no
    Referer, which would carry the Ingress path of the installation."""
    return f'<a href="{href}" target="_blank" rel="noopener noreferrer">{label}</a>'


_REPO = "https://github.com/xomtra/xomtra"
BACKUP_DOCS = f"{_REPO}/blob/main/docs/setup/backup.md"


def out_link(href: str, label: str) -> str:
    return _out(href, label)


FOOTER = (
    "<footer>"
    + _out(f"{_REPO}/releases/tag/v{__version__}", f"<code>xomtra {escape(__version__)}</code>")
    + " · "
    + _out("https://xomtra.com", "xomtra.com")
    + " · "
    + _out(f"{_REPO}/tree/main/docs", "Documentation")
    + " · "
    + _out(f"{_REPO}/issues/new", "Report a bug")
    + "</footer>"
)


#: What the banner says per cause (ADR 135 point 8); fixed texts, translated in i18n.json.
STALE_CAUSES = {
    "processing": "New data from Home Assistant are not processed.",
    "analysis": "The nightly analysis did not run.",
}


def _stale_banner(v: view.View) -> str:
    if not (v.admin and v.stale):
        return ""
    causes = "".join(f"<span>{escape(STALE_CAUSES[c])}</span> " for c in v.stale)
    return (
        f'<p class="bad banner"><span>The data are not current.</span> {causes}'
        f'<a href="{_REPO}/blob/main/docs/setup/troubleshooting.md">What to do</a></p>'
    )


def page(title: str, body: str, user: str | None) -> str:
    v = view.current.get()
    current = _section(title)
    links = ""
    for label, tabs in SECTIONS:
        shown_tabs = [t for t in tabs if _visible(t[0], v)]
        if shown_tabs:
            here = " aria-current=page" if current and current[0] == label else ""
            name = label if v.admin else OTHER_ROLES_ITEM
            links += f'<a href="{v.prefix}{shown_tabs[0][0]}"{here}>{escape(name)}</a>'
    heading, browser_title, tab_bar = title, title, ""
    if current:
        # A section the user has no item of (the reset with a setup code) keeps its name.
        own = not v.admin and any(_visible(t[0], v) for t in current[1])
        heading = OTHER_ROLES_ITEM if own else current[0]
        own_tabs = [t for t in current[1] if t[2] and _visible(t[0], v)]
        if not v.admin:
            browser_title = heading
        elif title != heading:
            browser_title = f"{title} · {heading}"
        if len(own_tabs) > 1:
            tab_bar = (
                '<nav class="tabs">'
                + "".join(
                    f'<a href="{v.prefix}{path}"{" aria-current=page" if name == title else ""}>'
                    f"{escape(tab)}</a>"
                    for path, name, tab in own_tabs
                )
                + "</nav>"
            )
    logout = (
        f'<form method="post" action="{v.prefix}/logout"><span class="muted">{e(user)}</span> '
        '<button type="submit">Sign out</button></form>'
        if user and v.sign_out
        else f'<span class="muted who">{e(user)}</span>'
        if user
        else ""
    )
    shown = escape(i18n.translate(heading, v.lang))
    in_tab = escape(" · ".join(i18n.translate(t, v.lang) for t in browser_title.split(" · ")))
    return i18n.translate(
        f"<!doctype html><html lang={v.lang}><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width, initial-scale=1">'
        f"<title>{in_tab} · xomtra admin</title>"
        f'<link rel=icon href="{v.prefix}/favicon.svg?v={ASSET_VERSION}" type="image/svg+xml">'
        f'<script src="{v.prefix}/ui.js?v={ASSET_VERSION}"></script>'
        f'<link rel=stylesheet href="{v.prefix}/static.css?v={ASSET_VERSION}"></head><body>'
        f'<header><a class=brand href="{v.prefix}/">{MARK}<b>xomtra</b><small>admin</small></a>'
        f"<nav>{links}</nav>{logout}</header>"
        f"<main>{_stale_banner(v)}<h1>{shown}</h1>{tab_bar}{body}</main>{FOOTER}</body></html>",
        v.lang,
    )


def _tip(label: str) -> str:
    text = TIPS["en"].get(label)
    return f' data-tip="{escape(label)}" title="{escape(text)}" tabindex=0' if text else ""


def _num(value: float, pct: bool) -> str:
    """A number with digit grouping; ui.js reformats it in Home Assistant's locale."""
    if pct:
        shown = f"{value:.1%}"
    elif isinstance(value, int):
        shown = f"{value:,}"
    elif abs(value) >= 1000:
        shown = f"{value:,.0f}"
    else:
        shown = f"{value:.4g}"
    kind = "p" if pct else "n"
    return f'<data class="{kind}" value="{value!r}">{escape(shown)}</data>'


# Date as the admin's language writes it (Intl.DateTimeFormat with 2-digit day and month
# gives the same); ui.js then follows Home Assistant's date format and time zone.
_DATE_FORMATS = {
    "en": "{m:02}/{d:02}/{y}",
    "cs": "{d}. {m}. {y}",
    "de": "{d:02}.{m:02}.{y}",
    "pl": "{d:02}.{m:02}.{y}",
    "nl": "{d:02}-{m:02}-{y}",
}


def local_date(value: date, lang: str | None = None) -> str:
    """``value`` in the date format of ``lang`` (default: the language of the request)."""
    lang = lang or view.current.get().lang
    pattern = _DATE_FORMATS.get(lang, _DATE_FORMATS["en"])
    return pattern.format(d=value.day, m=value.month, y=value.year)


def _when(value: datetime | date) -> str:
    """A time in UTC; ui.js shows it in Home Assistant's time zone and date format."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        utc = value.astimezone(UTC)
        iso = utc.isoformat(timespec="seconds").replace("+00:00", "Z")
        shown = f"{local_date(utc.date())} {utc:%H:%M} UTC"
    else:
        iso = value.isoformat()
        shown = local_date(value)
    return f'<time datetime="{iso}">{escape(shown)}</time>'


def fmt(value: Any, *, pct: bool = False) -> str:
    """A value for a table cell or card: numbers grouped, shares as %, times as <time>."""
    if isinstance(value, bool) or value is None:
        return e(value)
    if isinstance(value, (int, float)):
        return _num(value, pct)
    if isinstance(value, (datetime, date)):
        return _when(value)
    if isinstance(value, str) and _ISO.match(value):
        try:
            return _when(datetime.fromisoformat(value))
        except ValueError:
            pass
    return e(value)


def table(
    columns: Sequence[str],
    rows: Iterable[Sequence[Any]],
    numeric: set[int] | None = None,
    *,
    trusted_html: set[int] | None = None,
) -> str:
    """``trusted_html``: columns holding markup built by the app itself (not escaped)."""
    numeric, trusted = numeric or set(), trusted_html or set()

    pct = {i for i, c in enumerate(columns) if c in PERCENT}

    def cell(i: int, v: Any) -> str:
        if i in trusted:
            return f"<td>{v}</td>"
        shown = fmt(v, pct=i in pct)
        return f'<td class="num">{shown}</td>' if i in numeric else f"<td>{shown}</td>"

    head = "".join(
        f"<th{' class="num"' if i in numeric else ''}{_tip(c)}>{escape(c)}</th>"
        for i, c in enumerate(columns)
    )
    body = "".join("<tr>" + "".join(cell(i, v) for i, v in enumerate(r)) + "</tr>" for r in rows)
    return f'<div class="scroll"><table><tr>{head}</tr>{body}</table></div>'


def cards(items: Iterable[tuple[str, Any, str]]) -> str:
    """(label, value, css class of the value)."""
    return (
        '<div class="cards">'
        + "".join(
            f'<div class="card"><div class="muted"><span{_tip(label)}>{escape(label)}</span></div>'
            f'<div class="v {escape(cls)}">{fmt(value)}</div></div>'
            for label, value, cls in items
        )
        + "</div>"
    )


# Presentation attributes the stylesheet overrides; they keep the picture readable in
# both themes when the stylesheet is missing or stale (an SVG shape is black by default).
_FB = "#959cab"
_FB_LINE = f"fill='none' stroke='{_FB}' stroke-width='1.5'"


def _defs(p: str) -> str:
    """Arrow heads; ids per picture, a marker in a hidden SVG does not render."""
    return (
        "<defs>"
        + "".join(
            f"<marker id='{p}{n}' viewBox='0 0 10 10' refX='9' refY='5' markerWidth='7' "
            f"markerHeight='7' orient='auto-start-reverse'><path class='{cls}' "
            f"fill='{_FB}' d='M0 0L10 5L0 10z'/></marker>"
            for n, cls in (("a", "hd"), ("b", "hd req"))
        )
        + "</defs>"
    )


def _box(
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    title: str,
    lines: Sequence[str],
    us: bool = False,
    mono: str = "",
) -> str:
    out = (
        f"<rect class='box{' us' if us else ''}' {_FB_LINE} x='{x}' y='{y}' width='{w}' "
        f"height='{h}' rx='12'/>"
    )
    out += f"<text class='t' fill='{_FB}' x='{x + 18}' y='{y + 32}'>{escape(title)}</text>"
    for i, line in enumerate(lines):
        y_line = y + 56 + i * 18
        out += f"<text class='s' fill='{_FB}' x='{x + 18}' y='{y_line}'>{escape(line)}</text>"
    if mono:
        out += f"<text class='m' fill='{_FB}' x='{x + 18}' y='{y + h - 16}'>{escape(mono)}</text>"
    return out


def _line(cls: str, marker: str, d: str) -> str:
    return f"<path class='{cls}' {_FB_LINE} marker-end='url(#{marker})' d='{d}'/>"


def _label(x: int, y: int, text: str) -> str:
    return f"<text class='a' fill='{_FB}' x='{x}' y='{y}'>{escape(text)}</text>"


def _hotspot(x: int, y: int, w: int, href: str, label: str, *, download: bool = False) -> str:
    """A clickable pill on the picture (an SVG link, no script)."""
    dl = f" download='{escape(href.rsplit('/', 1)[-1])}'" if download else ""
    return (
        f"<a class='hot' href='{escape(href)}'{dl}>"
        f"<rect fill='#7d8bff' x='{x}' y='{y}' width='{w}' height='30' rx='15'/>"
        f"<text fill='#0b0c0f' x='{x + w // 2}' y='{y + 20}' text-anchor='middle'>"
        f"{escape(label)}</text></a>"
    )


AGENT = ("App", ("Claude Desktop, Claude Code", "or another MCP client"), "")
XOMTRA = (
    "xomtra",
    ("MCP server, checks the token", "own copy of the history,", "analyses"),
    "",
)
WEB = ("AI assistant", ("Claude, Grok, ChatGPT", "in the browser or app"), "")
SIGN_IN = ("Home Assistant", ("signs you in", "with two-factor authentication"), "")
HA = ("Home Assistant", ("entities, states", "and statistics"), "read only")


def token_flow() -> str:
    """How a token connects an LLM agent, xomtra and Home Assistant (Tokens page).

    The xomtra box carries the page's action: issue a token (jumps to the form,
    ``#issue``); the page of the new token has the Claude Desktop download. The arrow
    labels sit above and below the boxes (``top``), so that longer translations run
    over the gap between the boxes, never into a box.
    """
    top = 58
    issue = _hotspot(363, top + 104, 170, "#issue", "+ Issue a token")
    issue_t = _hotspot(38, 316, 170, "#issue", "+ Issue a token")
    wide = (
        f"<svg class='wide' viewBox='0 0 960 {top + 214}' role='img' aria-labelledby='flow-t'>"
        "<title id='flow-t'>The app sends requests with the token to xomtra; xomtra answers "
        "from its own copy of the Home Assistant history, which it reads from Home Assistant."
        "</title>"
        + _defs("w")
        + _box(4, top, 270, 150, title=AGENT[0], lines=AGENT[1], mono=AGENT[2])
        + _box(345, top, 270, 150, title=XOMTRA[0], lines=XOMTRA[1], us=True, mono=XOMTRA[2])
        + _box(686, top, 270, 150, title=HA[0], lines=HA[1], mono=HA[2])
        + issue
        + _line("ln req", "wb", f"M278 {top + 48}H339")
        + _label(280, 22, "1 request")
        + _label(280, 38, "+ Bearer token")
        + _line("ln", "wa", f"M341 {top + 102}H282")
        + _label(280, top + 176, "2 answer: data,")
        + _label(280, top + 192, "findings")
        + _line("ln ro", "wa", f"M682 {top + 75}H621")
        + _label(621, 22, "3 reads")
        + _label(621, 38, "continuously")
        + "</svg>"
    )
    # Hidden by attribute as well as by the stylesheet, so that only one picture shows
    # without it.
    tall = (
        "<svg class='tall' display='none' viewBox='0 0 330 560' role='img' "
        "aria-labelledby='flow-t2'>"
        "<title id='flow-t2'>App, xomtra and Home Assistant</title>"
        + _defs("t")
        + _box(20, 0, 290, 130, title=AGENT[0], lines=AGENT[1], mono=AGENT[2])
        + _box(20, 210, 290, 150, title=XOMTRA[0], lines=XOMTRA[1], us=True, mono=XOMTRA[2])
        + _box(20, 440, 290, 120, title=HA[0], lines=HA[1], mono=HA[2])
        + issue_t
        + _line("ln req", "tb", "M110 134V204")
        + _label(120, 165, "1 request")
        + _label(120, 180, "+ token")
        + _line("ln", "ta", "M230 206V138")
        + _label(238, 165, "2 answer")
        + _line("ln ro", "ta", "M165 436V366")
        + _label(175, 405, "3 reads")
        + "</svg>"
    )
    return (
        f"<figure class='flow'>{wide}{tall}<figcaption>The app sends every request with "
        "the token (1); xomtra answers within the token's role (2). xomtra only reads Home "
        "Assistant (3); the app never talks to it.</figcaption></figure>"
    )


def oauth_flow(*, code: bool = True) -> str:
    """How a connector of a web assistant signs in (ADR 126, page AI assistants): with
    Home Assistant and a pairing code, or (``code=False``) with Entra ID and none.

    The xomtra box jumps to the URL to copy (``#url``); the arrow labels sit above and
    below the boxes as in :func:`token_flow`.
    """
    idp = SIGN_IN if code else ("Entra ID", SIGN_IN[1][:1], "")
    back_w = _line("ln", "oa", "M341 160H282") + _label(280, 234, "3 pairing code")
    back_t = _line("ln", "pa", "M230 206V138") + _label(238, 172, "3 code")
    caption = (
        "The assistant connects with the URL (1), Home Assistant signs you in (2), and you "
        "confirm the assistant with its pairing code (3)."
        if code
        else "The assistant connects with the URL (1) and Entra ID signs you in (2)."
    )
    top = 58
    wide = (
        f"<svg class='wide' viewBox='0 0 960 {top + 214}' role='img' aria-labelledby='oflow-t'>"
        f"<title id='oflow-t'>{caption}</title>"
        + _defs("o")
        + _box(4, top, 270, 150, title=WEB[0], lines=WEB[1])
        + _box(345, top, 270, 150, title=XOMTRA[0], lines=("MCP server",), us=True)
        + _box(686, top, 270, 150, title=idp[0], lines=idp[1])
        + _hotspot(363, top + 104, 170, "#url", "The URL to copy")
        + _line("ln req", "ob", f"M278 {top + 48}H339")
        + _label(280, 22, "1 connector")
        + _label(280, 38, "+ URL")
        + (back_w if code else "")
        + _line("ln req", "ob", f"M621 {top + 75}H680")
        + _label(621, 22, "2 sign-in")
        + "</svg>"
    )
    tall = (
        "<svg class='tall' display='none' viewBox='0 0 330 560' role='img' "
        "aria-labelledby='oflow-t2'>"
        f"<title id='oflow-t2'>AI assistant, xomtra and {idp[0]}</title>"
        + _defs("p")
        + _box(20, 0, 290, 130, title=WEB[0], lines=WEB[1])
        + _box(20, 210, 290, 150, title=XOMTRA[0], lines=("MCP server",), us=True)
        + _box(20, 440, 290, 120, title=idp[0], lines=idp[1])
        + _hotspot(38, 316, 170, "#url", "The URL to copy")
        + _line("ln req", "pb", "M110 134V204")
        + _label(120, 172, "1 connector")
        + (back_t if code else "")
        + _line("ln req", "pb", "M165 366V436")
        + _label(175, 405, "2 sign-in")
        + "</svg>"
    )
    return f"<figure class='flow'>{wide}{tall}<figcaption>{caption}</figcaption></figure>"
