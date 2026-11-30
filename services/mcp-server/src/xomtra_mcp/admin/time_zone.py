"""Time zone on the admin page Analysis parameters (ADR 108 part 2).

Shows the effective time zone and where it comes from, and lets an admin choose one,
which then wins over every other source, or remove the choice (and the pin that kept an
older Docker installation on UTC) to follow Home Assistant again. The choice is written
through ``setup.time_zone_choose()``, which checks the name, and to the audit. The
other services read it within 10 minutes, without a restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import zoneinfo
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from hacore import timezone as tz
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.html import e
from xomtra_mcp.admin.view import prefix
from xomtra_mcp.audit import AuditError

PATH = "/analysis/time-zone"
REASON_MAX = 200

Audit = Callable[..., Awaitable[None]]
Form = Callable[..., Awaitable[dict[str, str]]]
Render = Callable[..., Awaitable[Response]]

SOURCES = {
    "admin": "chosen on this page",
    "env": "XOMTRA_TIMEZONE",
    "upgrade": "kept at UTC after the upgrade, as before",
    "ha": "Home Assistant",
    "os": "the container's TZ",
    "fallback": "none known, UTC",
}


@functools.cache
def zone_names() -> tuple[str, ...]:
    """The zones the page offers: IANA zones, not the old link names (tzdata-legacy)."""
    names = tz.canonical_zones() or {n for n in zoneinfo.available_timezones() if tz.valid(n) == n}
    return tuple(sorted(names))


class TimeZoneSection:
    def __init__(self, settings: AdminSettings, audit: Audit, form: Form) -> None:
        self.settings, self.audit, self.form = settings, audit, form

    async def html(self) -> str:
        effective = await asyncio.to_thread(self.settings.time_zone)
        try:
            stored = await asyncio.to_thread(self.settings.time_zone_stored)
        except tz.StoreError:
            stored = None
        source = SOURCES.get(effective.source, effective.source)
        html = (
            "<h2>Time zone</h2><p>Days, weeks, the hour of the day and the daily jobs use "
            f"<b><bdi>{e(effective.name)}</bdi></b> (source: {e(source)}).</p>"
        )
        if effective.source == "fallback":
            html += (
                "<p class=warn>No time zone is known: choose one here, or set the time zone "
                "of Home Assistant.</p>"
            )
        for warning in effective.skipped:
            html += f"<p class=warn>Skipped: {e(warning)}</p>"
        if self.settings.timezone.strip():
            html += "<p class=muted>A choice here wins over <code>XOMTRA_TIMEZONE</code>.</p>"
        if stored is not None and stored.ha:
            html += f"<p class=muted>Home Assistant: <bdi>{e(stored.ha)}</bdi></p>"
        chosen = stored.setting if stored is not None else None
        buttons = "<button name=action value=save>Save</button>"
        if chosen is not None:
            buttons += (
                " <button name=action value=follow formnovalidate>Follow Home Assistant</button>"
            )
        options = "".join(f"<option value='{e(n)}'>" for n in zone_names())
        return html + (
            f"<form class=filters method=post action='{prefix()}{PATH}'>"
            f"<input name=time_zone list=time-zones size=24 maxlength=64 required "
            f"value='{e(chosen or '')}' placeholder='Europe/Prague'>"
            f"<datalist id=time-zones>{options}</datalist>"
            f"<input name=reason size=18 maxlength={REASON_MAX} "
            "placeholder='reason (optional)'>"
            f"{buttons}</form>"
            "<p class=muted>The services use a change within 10 minutes; the stored data "
            "stay in UTC.</p>"
        )

    async def post(self, request: Request, user: dict[str, Any], render: Render) -> Response:
        form = await self.form(request)
        action = form.get("action", "save")
        reason = form.get("reason", "")[:REASON_MAX] or None
        name: str | None = None
        if action == "save":
            name = tz.valid(form.get("time_zone", ""))
            if name is None:
                return await render(
                    request,
                    user,
                    note="<p class=bad>Not an IANA time zone name, such as Europe/Prague.</p>",
                    status_code=400,
                )
        elif action != "follow":
            return await render(
                request, user, note="<p class=bad>Unknown action.</p>", status_code=400
            )
        arguments = {"time_zone": name, "reason": reason}
        not_saved = "<p class=bad>Not saved: the settings store or audit is unavailable.</p>"
        try:  # audited before it takes effect: no choice without its record
            await self.audit("time_zone_setting", user, arguments=arguments)
        except AuditError:
            return await render(request, user, note=not_saved, status_code=503)
        try:
            await asyncio.to_thread(
                self.settings.choose_time_zone, name, str(user.get("username") or "admin")
            )
        except ValueError as err:  # the database does not know the name
            with contextlib.suppress(AuditError):
                await self.audit(
                    "time_zone_setting",
                    user,
                    outcome="error",
                    error=str(err),
                    arguments=arguments,
                )
            return await render(
                request,
                user,
                note=f"<p class=bad>Not saved: {e(err)}.</p>",
                status_code=400,
            )
        except tz.StoreError as err:
            with contextlib.suppress(AuditError):
                await self.audit(
                    "time_zone_setting",
                    user,
                    outcome="error",
                    error=str(err)[:200],
                    arguments=arguments,
                )
            return await render(request, user, note=not_saved, status_code=503)
        return RedirectResponse(f"{prefix()}/analysis", status_code=303)
