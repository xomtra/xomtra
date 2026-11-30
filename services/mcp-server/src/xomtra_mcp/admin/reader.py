"""Admin page MCP roles > xomtra.Reader (/roles/xomtra.Reader, ADR 097).

What the role xomtra.Reader may not see through MCP: whole domains, other patterns of the
policy (location sensors), single entities (exceptions both ways), the state attributes,
the views it may read and its row limit. The defaults come from the policy file; every
change is appended to ``access.role_grant_change`` with who, when and why, and to the
audit. The MCP server reads the setting at most every 30 seconds and applies it inside
the database, in every tool including ``query_sql``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import duckdb
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from xomtra_mcp.admin.html import cards, e, page, table
from xomtra_mcp.admin.view import prefix
from xomtra_mcp.audit import AuditError
from xomtra_mcp.data import KNOWN_VIEWS, DataAccess
from xomtra_mcp.policy import ALL, Policy
from xomtra_mcp.reader_filter import (
    DOMAIN_PATTERN,
    ENTITY_ID,
    MAX_ROWS,
    MIN_ROWS,
    REASON_MAX,
    ROLE,
    ReaderFilter,
    ReaderFilterError,
    ReaderFilterStore,
    ReaderFilterStoreError,
)

logger = logging.getLogger(__name__)

TITLE = "xomtra.Reader"
PATH = "/reader"  # POST target of the form; GET redirects to ROLE_PATH
ROLE_PATH = "/roles/xomtra.Reader"
SEARCH_LIMIT = 20

Audit = Callable[..., Awaitable[None]]
Form = Callable[..., Awaitable[dict[str, str]]]

# Patterns of the packaged policy that are not a domain, with a name for the page.
PATTERN_LABELS = {
    "*_location": "location sensors",
    "*_geocoded_location": "geocoded location sensors",
}


@dataclass(frozen=True, slots=True)
class Hidden:
    """One line of what the Reader does not see, for the page and the token form."""

    label: str  # a domain or a pattern
    entities: int | None  # None: the lake is not readable
    domain: bool


def defaults(policy: Policy) -> ReaderFilter:
    """The Reader's setting as the policy file defines it."""
    grant = policy.roles.get(ROLE)
    if grant is None:
        return ReaderFilter()
    views = KNOWN_VIEWS if ALL in grant.views else grant.views & KNOWN_VIEWS
    return ReaderFilter.build(
        grant.deny_entities,
        grant.allow_entities,
        ("states", "attributes") in grant.hide_columns,
        sorted(views),
        grant.max_rows,
    )


def effective(stored: ReaderFilter | None, policy: Policy) -> ReaderFilter:
    base = defaults(policy)
    if stored is None:
        return base
    return ReaderFilter(
        stored.deny,
        stored.allow,
        stored.hide_attributes,
        base.views if stored.views is None else stored.views,
        base.max_rows if stored.max_rows is None else stored.max_rows,
        stored.known_domains,
    )


def _with(current: ReaderFilter, **changes: Any) -> ReaderFilter:
    parts = {
        "deny": current.deny,
        "allow": current.allow,
        "hide_attributes": current.hide_attributes,
        "views": current.views,
        "max_rows": current.max_rows,
        "known_domains": current.known_domains,
    } | changes
    return ReaderFilter.build(**parts)


# ---- the lake (trusted, fixed SQL) -------------------------------------------------


def domain_counts(data: DataAccess | None) -> dict[str, int] | None:
    if data is None:
        return None
    try:
        with data.trusted_cursor() as cur:
            rows = cur.execute(
                "SELECT split_part(entity_id, '.', 1) AS d, count(*) FROM lake.silver.entities "
                "GROUP BY d"
            ).fetchall()
    except duckdb.Error:
        return None
    return {str(d): int(n) for d, n in rows}


def pattern_counts(data: DataAccess | None, patterns: list[str]) -> dict[str, int] | None:
    if data is None:
        return None
    if not patterns:
        return {}
    try:
        with data.trusted_cursor() as cur:
            return {
                p: int(
                    cur.execute(
                        "SELECT count(*) FROM lake.silver.entities WHERE entity_id GLOB ?", [p]
                    ).fetchone()[0]  # type: ignore[index]
                )
                for p in patterns
            }
    except duckdb.Error:
        return None


def search(data: DataAccess | None, query: str) -> list[tuple[str, str | None]] | None:
    if data is None:
        return None
    words = query.lower().split()[:5]
    if not words:
        return []
    where = " AND ".join(
        "contains(lower(concat_ws(' ', entity_id, name, area_name, device_name)), ?)" for _ in words
    )
    try:
        with data.trusted_cursor() as cur:
            rows = cur.execute(
                f"SELECT entity_id, name FROM lake.silver.entities WHERE {where} "  # noqa: S608 - fixed SQL
                f"ORDER BY entity_id LIMIT {SEARCH_LIMIT}",
                words,
            ).fetchall()
    except duckdb.Error:
        return None
    return [(str(r[0]), None if r[1] is None else str(r[1])) for r in rows]


def hidden_summary(
    setting: ReaderFilter, data: DataAccess | None
) -> tuple[list[Hidden], int | None]:
    """Hidden domains and patterns with their entity counts, and the total."""
    counts = domain_counts(data)
    patterns = pattern_counts(data, list(setting.patterns))
    out = [
        Hidden(d, None if counts is None else counts.get(d, 0), domain=True)
        for d in setting.domains
    ]
    out += [
        Hidden(p, None if patterns is None else patterns.get(p, 0), domain=False)
        for p in setting.patterns
    ]
    out.sort(key=lambda h: (-(h.entities or 0), h.label))
    total = None if counts is None or patterns is None else sum(h.entities or 0 for h in out)
    return out, total


def hidden_label(h: Hidden) -> str:
    """HTML: a domain in code, a known pattern by name, another pattern in code."""
    if h.domain:
        return f"<code>{e(h.label)}</code>"
    name = PATTERN_LABELS.get(h.label)
    return f"{e(name)} <code>{e(h.label)}</code>" if name else f"<code>{e(h.label)}</code>"


# ---- page --------------------------------------------------------------------------


class ReaderPage:
    def __init__(
        self,
        store: ReaderFilterStore | None,
        data: DataAccess | None,
        policy: Policy,
        audit: Audit,
        form: Form,
    ) -> None:
        self.store = store
        self.data = data
        self.policy = policy
        self._audit = audit
        self._form = form

    def current(self) -> ReaderFilter:
        """The setting in force (raises ReaderFilterStoreError)."""
        stored = self.store.current() if self.store is not None else None
        return effective(stored, self.policy)

    def _unavailable(self, user: dict[str, Any], status_code: int = 503) -> Response:
        return HTMLResponse(
            page(
                TITLE, "<p class=bad>The settings store is unavailable.</p>", user.get("username")
            ),
            status_code,
        )

    async def show(
        self,
        request: Request,
        user: dict[str, Any],
        note: str = "",
        status_code: int = 200,
    ) -> Response:
        if self.store is None:
            return self._unavailable(user)
        try:
            stored = await asyncio.to_thread(self.store.current)
            history = await asyncio.to_thread(self.store.history, 10)
        except ReaderFilterStoreError:
            return self._unavailable(user)
        setting = effective(stored, self.policy)
        base = defaults(self.policy)
        query = request.query_params.get("q", "")[:100]
        counts = await asyncio.to_thread(domain_counts, self.data)
        patterns = sorted(set(setting.patterns) | set(base.patterns))
        pattern_n = await asyncio.to_thread(pattern_counts, self.data, patterns)
        _, total = await asyncio.to_thread(hidden_summary, setting, self.data)
        body = (
            note + "<p class=muted>The role xomtra.Reader is for people and devices that should "
            "not see everything: tokens with the role Reader and Home Assistant users you "
            "gave the role Reader. What is hidden here is removed inside the database, in "
            "every MCP tool including query_sql; asking for a hidden entity is refused "
            "and recorded in the audit log. xomtra.Admin always sees everything.</p>"
            "<p class=muted>A change applies within 30 seconds, without a restart. Every "
            "change is kept with who made it, when and why.</p>"
            + cards(
                [
                    ("hidden entities", total, "warn" if total else ""),
                    ("hidden domains", len(setting.domains), ""),
                    ("exceptions", len(setting.allow) + len(setting.entities), ""),
                    (
                        "state attributes",
                        "hidden" if setting.hide_attributes else "visible",
                        "" if setting.hide_attributes else "warn",
                    ),
                ]
            )
            + self._domains_form(setting, base, counts, patterns, pattern_n)
            + self._exceptions(setting, query)
            + self._history(history)
        )
        if stored is None:
            body = "<p class=ok>The defaults are in force.</p>" + body
        return HTMLResponse(page(TITLE, body, user.get("username")), status_code)

    def _domains_form(
        self,
        setting: ReaderFilter,
        base: ReaderFilter,
        counts: dict[str, int] | None,
        patterns: list[str],
        pattern_n: dict[str, int] | None,
    ) -> str:
        hidden = set(setting.domains)
        default = set(base.domains)
        known = setting.known_domains
        new = set() if known is None else set(counts or {}) - set(known)
        domains = sorted(
            set(counts or {}) | hidden | default,
            key=lambda d: (d not in new, d not in hidden, -(counts or {}).get(d, 0), d),
        )
        rows = []
        for d in domains:
            box = (
                f"<input type=hidden name='ld:{e(d)}' value=1>"
                f"<input type=checkbox name='d:{e(d)}' value=1"
                f"{'' if d in hidden else ' checked'} aria-label='may read'>"
            )
            rows.append(
                [
                    box,
                    f"<code>{e(d)}</code>",
                    None if counts is None else counts.get(d, 0),
                    "<span class=warn>new since the last change</span>"
                    if d in new
                    else "hidden by default"
                    if d in default
                    else "",
                ]
            )
        for p in patterns:
            box = (
                f"<input type=hidden name='lp:{e(p)}' value=1>"
                f"<input type=checkbox name='p:{e(p)}' value=1"
                f"{'' if p in setting.patterns else ' checked'} aria-label='may read'>"
            )
            rows.append(
                [
                    box,
                    hidden_label(Hidden(p, None, domain=False)),
                    None if pattern_n is None else pattern_n.get(p, 0),
                    "hidden by default" if p in base.patterns else "",
                ]
            )
        lake = (
            ""
            if counts is not None
            else "<p class=warn>The lake cannot be read now: the numbers of entities are "
            "missing.</p>"
        )
        views = "".join(
            f"<label><input type=checkbox name='v:{e(v)}' value=1"
            f"{' checked' if v in (setting.views or ()) else ''}> <code>{e(v)}</code></label> "
            for v in sorted(KNOWN_VIEWS)
        )
        default_views = ", ".join(sorted(base.views or ()))
        return (
            f"<form method=post action='{prefix()}{PATH}'>"
            "<input type=hidden name=action value=save>"
            "<h2>Domains and patterns</h2>"
            "<p class=muted>Tick what the Reader may read. What is not ticked is hidden "
            "from it; domains that appear later are readable until you untick them.</p>"
            + lake
            + table(["may read", "domain", "entities", ""], rows, {2}, trusted_html={0, 1, 3})
            + "<h2>State attributes</h2>"
            "<p><label><input type=checkbox name=show_attributes value=1"
            f"{'' if setting.hide_attributes else ' checked'}> "
            "the Reader may read the column attributes of states</label></p>"
            "<p class=muted>Attributes carry free text such as media titles, addresses, "
            "coordinates or e-mails, also in domains that are not hidden.</p>"
            "<h2>Views and rows</h2>"
            "<p class=muted>Views the Reader may read in query_sql and the data tools. "
            "Without a view, the tools that use it return nothing.</p>"
            f"<p class=filters>{views}</p>"
            f"<p class=muted>Default views: <code>{e(default_views)}</code></p>"
            "<p><label>rows per call "
            f"<input type=number name=max_rows min={MIN_ROWS} max={MAX_ROWS} "
            f"value={int(setting.max_rows or base.max_rows or 1000)}></label></p>"
            f"<p class=muted>Default: <code>{e(base.max_rows)}</code></p>"
            "<p class=filters>"
            f"<input name=reason maxlength={REASON_MAX} placeholder='reason (optional)'>"
            "<button>Save</button>"
            "<button name=action value=reset>Back to defaults</button></p>"
            "</form>"
        )

    def _exceptions(self, setting: ReaderFilter, query: str) -> str:
        rows = [
            [
                f"<code>{e(a)}</code>",
                "visible",
                self._entity_button(a, "remove", "Remove exception"),
            ]
            for a in setting.allow
        ] + [
            [f"<code>{e(h)}</code>", "hidden", self._entity_button(h, "remove", "Remove exception")]
            for h in setting.entities
        ]
        listed = (
            table(["entity", "for Reader", ""], rows, trusted_html={0, 2})
            if rows
            else "<p class=muted>No exceptions.</p>"
        )
        found = ""
        if query:
            results = search(self.data, query)
            if results is None:
                found = "<p class=warn>The lake cannot be read now.</p>"
            elif not results:
                found = "<p class=muted>Nothing found.</p>"
            else:
                probe = _probe(setting)
                found = table(
                    ["entity", "name", "for Reader", ""],
                    [
                        [
                            f"<code>{e(eid)}</code>",
                            f"<bdi>{e(name)}</bdi>" if name else None,
                            "visible" if probe(eid) else "hidden",
                            self._entity_button(eid, "show", "Show to Reader")
                            if not probe(eid)
                            else self._entity_button(eid, "hide", "Hide from Reader"),
                        ]
                        for eid, name in results
                    ],
                    trusted_html={0, 1, 3},
                )
        return (
            "<h2>Exceptions for single entities</h2>"
            "<p class=muted>Show one entity of a hidden domain (for example one "
            "device_tracker for the presence at home), or hide one entity of a visible "
            "domain. An exception wins over the domain.</p>"
            + listed
            + "<form class=filters method=get>"
            f"<input name=q value='{e(query)}' maxlength=100 placeholder='search entities'>"
            "<button>Search</button></form>" + found
        )

    @staticmethod
    def _entity_button(entity_id: str, action: str, label: str) -> str:
        return (
            f"<form method=post action='{prefix()}{PATH}'>"
            f"<input type=hidden name=action value={action}>"
            f"<input type=hidden name=entity value='{e(entity_id)}'>"
            f"<button>{label}</button></form>"
        )

    @staticmethod
    def _history(history: list[Any]) -> str:
        if not history:
            return ""
        rows = [
            [
                c.changed_at,
                c.changed_by,
                "back to defaults" if c.value is None else _describe(c.value),
                f"<bdi>{e(c.reason)}</bdi>" if c.reason else None,
            ]
            for c in history
        ]
        return "<h2>Changes</h2>" + table(
            ["when", "by", "setting", "reason"], rows, trusted_html={2, 3}
        )

    # ---- changes -------------------------------------------------------------------

    async def post(self, request: Request, user: dict[str, Any]) -> Response:
        if self.store is None:
            return self._unavailable(user)
        form = await self._form(request, 200_000)
        action = form.get("action", "save")
        reason = form.get("reason", "")[:REASON_MAX] or None
        try:
            stored = await asyncio.to_thread(self.store.current)
        except ReaderFilterStoreError:
            return self._unavailable(user)
        before = effective(stored, self.policy)
        try:
            new = self._apply(before, action, form)
        except ReaderFilterError as err:
            return await self.show(
                request, user, note=f"<p class=bad>{e(err)}</p>", status_code=400
            )
        try:
            await asyncio.to_thread(self.store.save, new, user.get("username"), reason)
            await self._audit(
                "reader_filter",
                user,
                arguments={
                    "action": action,
                    "entity": form.get("entity") or None,
                    "value": None if new is None else new.to_json(),
                    "reason": reason,
                },
            )
        except (ReaderFilterStoreError, AuditError):
            return await self.show(
                request,
                user,
                note="<p class=bad>Not saved: the settings store or audit is unavailable.</p>",
                status_code=503,
            )
        return RedirectResponse(f"{prefix()}{ROLE_PATH}", status_code=303)

    def _apply(
        self, current: ReaderFilter, action: str, form: dict[str, str]
    ) -> ReaderFilter | None:
        if action == "reset":
            return None
        if action == "save":
            # Every listed domain and pattern comes with a hidden field (ld:, lp:); the
            # ticked ones (d:, p:) may be read, the others are hidden.
            readable = {k for k in form if k.startswith(("d:", "p:"))}
            domains = [k[3:] for k in form if k.startswith("ld:") and f"d:{k[3:]}" not in readable]
            bad = [d for d in domains if not DOMAIN_PATTERN.match(f"{d}.*")]
            if bad:
                raise ReaderFilterError("Unknown domain.")
            patterns = [k[3:] for k in form if k.startswith("lp:") and f"p:{k[3:]}" not in readable]
            views = [k[2:] for k in form if k.startswith("v:")]
            try:
                rows = int(form.get("max_rows", ""))
            except ValueError as err:
                raise ReaderFilterError(
                    f"Enter the rows per call as a number from {MIN_ROWS} to {MAX_ROWS}."
                ) from err
            if not MIN_ROWS <= rows <= MAX_ROWS:
                raise ReaderFilterError(
                    f"Enter the rows per call as a number from {MIN_ROWS} to {MAX_ROWS}."
                )
            listed = [k[3:] for k in form if k.startswith("ld:")]
            if any(not DOMAIN_PATTERN.match(f"{d}.*") for d in listed):
                raise ReaderFilterError("Unknown domain.")
            return _with(
                current,
                known_domains=listed,
                deny=[f"{d}.*" for d in domains] + patterns + list(current.entities),
                hide_attributes=form.get("show_attributes") != "1",
                views=views,
                max_rows=rows,
            )
        entity = form.get("entity", "")[:255]
        if action not in ("hide", "show", "remove") or not ENTITY_ID.match(entity):
            raise ReaderFilterError("Unknown entity.")
        deny = [p for p in current.deny if p != entity]
        allow = [a for a in current.allow if a != entity]
        if action == "hide":
            deny.append(entity)
        elif action == "show":
            allow.append(entity)
        return _with(current, deny=deny, allow=allow)


def _probe(setting: ReaderFilter) -> Callable[[str], bool]:
    import fnmatch  # noqa: PLC0415 - only for the search results

    def visible(entity_id: str) -> bool:
        if entity_id in setting.allow:
            return True
        return not any(fnmatch.fnmatchcase(entity_id, p) for p in setting.deny)

    return visible


def _describe(value: ReaderFilter) -> str:
    """HTML: a short description of a stored setting for the history."""
    parts = []
    if value.domains:
        parts.append(" ".join(f"<code>{e(d)}</code>" for d in value.domains))
    if value.patterns:
        parts.append(" ".join(f"<code>{e(p)}</code>" for p in value.patterns))
    if value.allow:
        parts.append("visible: " + " ".join(f"<code>{e(a)}</code>" for a in value.allow))
    if value.entities:
        parts.append("hidden: " + " ".join(f"<code>{e(h)}</code>" for h in value.entities))
    parts.append("attributes hidden" if value.hide_attributes else "attributes visible")
    if value.views is not None:
        parts.append(f"{len(value.views)} views")
    if value.max_rows is not None:
        parts.append(f"<code>{e(value.max_rows)}</code> rows")
    return "<br>".join(f"<span>{p}</span>" for p in parts)
