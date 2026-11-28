"""Admin page HA instance (/instance): the Home Assistant instance the data belong to,
and starting over with another one (ADR 096).

Every new connection is checked against the instance the data are bound to: the setup
page before it stores a new URL or token, the ingest after every connect (it records a
conflict and writes nothing when another instance answers). When the instances differ,
the administrator decides:

* no: nothing changes; a new connection is not stored, and the ingest keeps writing
  nothing until the connection points to the data's instance again;
* yes: the data of the old instance are dropped (the Data Lake: catalog in Postgres and
  data files in S3 or on disk; dismissed findings; Claude connector sign-ins with Home
  Assistant) and xomtra starts over with the new instance. Before that the page asks
  for a backup (an export to a directory comes with ADR 093) and the confirmation
  word typed in.

The reset runs in this process: it records ``setup.data_reset`` (from then on nothing
writes to the lake), waits until the writers have noticed, wipes the lake, stores the
new connection and binds the new instance in one transaction.
"""

from __future__ import annotations

import asyncio
import json
import logging
import unicodedata
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol

from hacore.ha_instance import (
    Binding,
    Identity,
    InstanceStore,
    InstanceStoreError,
    MemoryInstanceStore,
    Origin,
    PostgresInstanceStore,
    same_instance,
)
from xomtra_mcp.admin.html import BACKUP_DOCS, cards, e, fmt, out_link, table
from xomtra_mcp.admin.view import prefix

logger = logging.getLogger(__name__)

TITLE = "HA instance"
PATH = "/instance"
RESET_PATH = "/instance/reset"
# The word to type, in the language of the page; any of them is accepted.
CONFIRM_WORDS = {
    "en": "DELETE",
    "cs": "SMAZAT",
    "de": "LÖSCHEN",
    "pl": "USUŃ",
    "nl": "VERWIJDEREN",
}
# 'exported' comes with the export of ADR 093.
BACKUP_CHOICES = ("backed_up", "none")
# Shown in the tables (translated).
ORIGINS = {
    "connect": "first connection",
    "migration": "existing data",
    "lake": "data in the lake",
    "reset": "after a reset",
}
BACKUPS = {"backed_up": "backed up", "exported": "exported", "none": "no backup"}
OUTCOMES = {"ok": "done", "error": "failed"}
# The stream flushes every 30 s and reads the binding at most every 10 s.
RESET_GRACE = 45.0


class ResetRunningError(Exception):
    """Another reset of the data has not finished yet."""


@dataclass(frozen=True, slots=True)
class Reset:
    id: int
    old_instance: str | None
    new_instance: str | None
    backup: str
    requested_at: datetime | None
    requested_by: str | None
    finished_at: datetime | None
    outcome: str | None
    error: str | None
    result: dict[str, Any] | None


class AdminInstanceStore(InstanceStore, Protocol):
    def instances(self, limit: int = 10) -> list[dict[str, Any]]: ...
    def latest_conflict(self) -> dict[str, Any] | None: ...
    def resets(self, limit: int = 10) -> list[Reset]: ...
    def start_reset(self, old_instance: str | None, backup: str, by: str) -> int: ...
    def finish_reset(
        self,
        reset_id: int,
        by: str,
        *,
        identity: Identity | None,
        url: str | None,
        error: str | None,
        result: dict[str, Any],
    ) -> str | None: ...


def confirmed(word: str) -> bool:
    typed = unicodedata.normalize("NFC", word.strip()).casefold()
    return any(typed == w.casefold() for w in CONFIRM_WORDS.values())


class PostgresAdminInstanceStore(PostgresInstanceStore):
    """The admin role: reads the tables, starts and finishes resets."""

    def _rows(self, sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        import psycopg2  # noqa: PLC0415 - only needed with a database

        try:
            with (
                closing(psycopg2.connect(self._dsn, connect_timeout=5)) as conn,
                conn,
                conn.cursor() as cur,
            ):
                cur.execute(sql, args)
                return list(cur.fetchall()) if cur.description else []
        except psycopg2.Error as err:
            raise InstanceStoreError(f"Home Assistant instance binding unavailable: {err}") from err

    def instances(self, limit: int = 10) -> list[dict[str, Any]]:
        cols = (
            "id",
            "location_name",
            "ha_version",
            "url",
            "origin",
            "bound_at",
            "bound_by",
            "checked_at",
            "released_at",
            "released_by",
        )
        rows = self._rows(
            "SELECT id::text, location_name, ha_version, url, origin, bound_at, bound_by, "
            "checked_at, released_at, released_by FROM setup.ha_instance "
            "ORDER BY bound_at DESC LIMIT %s",
            (limit,),
        )
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def latest_conflict(self) -> dict[str, Any] | None:
        rows = self._rows(
            "SELECT c.url, c.location_name, c.ha_version, c.seen_at, c.seen_by "
            "FROM setup.ha_instance_conflict c JOIN setup.ha_instance i "
            "ON i.id = c.instance_id AND i.released_at IS NULL "
            "ORDER BY c.seen_at DESC LIMIT 1"
        )
        if not rows:
            return None
        url, loc, ver, seen_at, seen_by = rows[0]
        return {
            "url": url,
            "location_name": loc,
            "ha_version": ver,
            "seen_at": seen_at,
            "seen_by": seen_by,
        }

    def resets(self, limit: int = 10) -> list[Reset]:
        rows = self._rows(
            "SELECT id, old_instance::text, new_instance::text, backup, requested_at, "
            "requested_by, finished_at, outcome, error, result FROM setup.data_reset "
            "ORDER BY id DESC LIMIT %s",
            (limit,),
        )
        return [Reset(*r) for r in rows]

    def start_reset(self, old_instance: str | None, backup: str, by: str) -> int:
        import psycopg2  # noqa: PLC0415

        try:
            rows = self._rows(
                "INSERT INTO setup.data_reset (old_instance, backup, requested_by) "
                "VALUES (%s::uuid, %s, %s) RETURNING id",
                (old_instance, backup, by),
            )
        except InstanceStoreError as err:
            if isinstance(err.__cause__, psycopg2.errors.UniqueViolation):
                raise ResetRunningError("A reset of the data is running") from err
            raise
        return int(rows[0][0])

    def finish_reset(
        self,
        reset_id: int,
        by: str,
        *,
        identity: Identity | None,
        url: str | None,
        error: str | None,
        result: dict[str, Any],
    ) -> str | None:
        import psycopg2  # noqa: PLC0415

        payload = json.dumps(result, default=str)
        try:
            with (
                closing(psycopg2.connect(self._dsn, connect_timeout=5)) as conn,
                conn,
                conn.cursor() as cur,
            ):
                if error is not None or identity is None:
                    cur.execute(
                        "UPDATE setup.data_reset SET finished_at = now(), outcome = 'error', "
                        "error = %s, result = %s WHERE id = %s AND finished_at IS NULL",
                        ((error or "no instance")[:1000], payload, reset_id),
                    )
                    return None
                cur.execute(
                    "UPDATE setup.ha_instance SET released_at = now(), released_by = %s "
                    "WHERE released_at IS NULL",
                    (by,),
                )
                cur.execute(
                    "INSERT INTO setup.ha_instance (fingerprint, location_name, ha_version, url, "
                    "origin, bound_by, checked_at) VALUES (%s, %s, %s, %s, 'reset', %s, now()) "
                    "RETURNING id::text",
                    (identity.sample, identity.location_name, identity.ha_version, url, by),
                )
                row = cur.fetchone()
                new_id = str(row[0]) if row else None
                # Dismissals name entities of the old instance; sign-ins with its HA
                # accounts must not reach the new instance's data.
                reason = f"reset of the data by {by}"[:200]
                cur.execute(
                    "UPDATE analysis.finding_dismissal SET revoked_at = now(), revoked_by = %s "
                    "WHERE revoked_at IS NULL",
                    (reason,),
                )
                cur.execute(
                    "UPDATE access.session SET revoked_at = now(), revoked_by = %s "
                    "WHERE revoked_at IS NULL AND idp = 'ha'",
                    (reason,),
                )
                cur.execute(
                    "UPDATE setup.data_reset SET new_instance = %s::uuid, finished_at = now(), "
                    "outcome = 'ok', result = %s WHERE id = %s",
                    (new_id, payload, reset_id),
                )
                return new_id
        except psycopg2.Error as err:
            raise InstanceStoreError(f"Reset of the data not recorded: {err}") from err


# ---- page -----------------------------------------------------------------------------

Audit = Callable[..., Awaitable[None]]


def _hidden(name: str, value: str) -> str:
    return f"<input type=hidden name={name} value='{e(value)}'>"


def instance_name(location_name: str | None, instance_id: str | None) -> str:
    """User text (the HA location name) in <bdi>, which the translation leaves alone."""
    if location_name:
        return f"<bdi>{e(location_name)}</bdi>"
    return "an unnamed instance" if instance_id else "none"


@dataclass(frozen=True, slots=True)
class Target:
    """The instance to start over with: its identity and where it answers."""

    identity: Identity
    url: str
    # The sealed new connection of the setup page (None: the current connection).
    pending: str = ""
    code: str = ""


class ResetFlow:
    """The steps of the question and the reset; the app supplies I/O."""

    def __init__(
        self,
        store: AdminInstanceStore | None,
        audit: Audit,
        *,
        wipe: Callable[[], dict[str, Any]],
        grace: float = RESET_GRACE,
        addon: bool = False,
    ) -> None:
        self.store = store
        self._audit = audit
        self._wipe = wipe
        self.grace = grace
        self.addon = addon
        self.task: asyncio.Task[None] | None = None
        self.finished_at: datetime | None = None

    # ---- reading ----------------------------------------------------------------

    async def state(self) -> Binding | None:
        if self.store is None:
            return None
        try:
            return await asyncio.to_thread(self.store.state)
        except InstanceStoreError as err:
            logger.warning("%s", err)
            return None

    def differs(self, state: Binding | None, identity: Identity) -> bool:
        return bool(
            state is not None
            and state.id is not None
            and not same_instance(state.fingerprint, identity.fingerprint)
        )

    # ---- the steps ----------------------------------------------------------------

    def _form(self, target: Target, step: str, inner: str, button: str, extra: str = "") -> str:
        return (
            f"<form method=post action='{prefix()}{RESET_PATH}'>"
            + _hidden("step", step)
            + (_hidden("pending", target.pending) if target.pending else "")
            + (_hidden("code", target.code) if target.code else "")
            + extra
            + inner
            + f"<p>{button}</p></form>"
        )

    def ask(self, state: Binding, target: Target, *, from_setup: bool) -> str:
        """Step 1: another instance; drop the data and start over?"""
        new = instance_name(target.identity.location_name, "new")
        old = instance_name(state.location_name, state.id)
        keep_note = (
            "If you answer no, the new connection is not stored and nothing changes."
            if from_setup
            else "If you answer no, nothing changes: xomtra keeps the data and writes nothing "
            "new until the connection points to the instance of the data again."
        )
        return (
            "<p class='bad loud'>This is another Home Assistant instance.<span class=more>"
            "The Home Assistant at "
            f"<code>{e(target.url)}</code> ({new}) is not the instance the data in xomtra "
            f"come from ({old}, data ID <code>{e(state.id)}</code>). xomtra keeps the data "
            "of one instance only: states and statistics of two instances would mix.</span>"
            f"<span class=more>{keep_note}</span></p>"
            "<h2>Drop the stored data and start over with this instance?</h2>"
            + self._form(
                target,
                "backup",
                "",
                "<button>Yes, continue</button>",
            )
            + self._form(target, "keep", "", "<button class=secondary>No, keep the data</button>")
        )

    def backup(self, target: Target) -> str:
        """Step 2: back up the data first?"""
        how = (
            "Create a backup of the add-on in Home Assistant (Settings, System, Backups). It "
            "keeps the settings, tokens and audit log, not the Data Lake."
            if self.addon
            else "Make a hot backup of the Docker installation as the guide describes (pg_dump"
            " of the databases, the Data Lake through S3, the secrets volume)."
        )
        link = (
            "" if self.addon else " " + out_link(BACKUP_DOCS, "Backups of the Docker installation")
        )
        return (
            "<h2>Back up the current data first?</h2>"
            "<p>The data cannot be restored from xomtra after they are dropped.</p>"
            + self._form(
                target,
                "final",
                "<label class=choice><input type=radio name=backup value=exported disabled> "
                "Export the data to a directory first</label>"
                "<p class=muted>Coming soon: an export into a directory you choose, which a new "
                "installation can import (ADR 093). Until then, back up the data as below."
                "</p>"
                "<label class=choice><input type=radio name=backup value=backed_up required> "
                "I have backed up the data</label>"
                f"<p class=muted>{how}{link}</p>"
                "<label class=choice><input type=radio name=backup value=none> "
                "Continue without a backup</label>",
                "<button>Continue</button>",
            )
        )

    def final(self, target: Target, backup: str, lang: str, error: str | None = None) -> str:
        """Step 3: what goes, what stays; type the word."""
        word = CONFIRM_WORDS.get(lang, CONFIRM_WORDS["en"])
        return (
            (f"<p class=bad>{e(error)}</p>" if error else "")
            + "<h2>Drop the data and start over</h2>"
            "<p>Dropped:</p><ul>"
            "<li>all states, statistics, registries, the catalog and the findings in the Data "
            "Lake (its catalog in Postgres and its files)</li>"
            "<li>dismissed findings</li>"
            "<li>sign-ins of the Claude connector with Home Assistant accounts</li></ul>"
            "<p>Kept: personal MCP tokens, analysis parameters, retention, answer sets and the "
            "audit log.</p>"
            "<p>The new instance's history then loads as on a new installation: long-term "
            "statistics within the hour, states from now on.</p>"
            + self._form(
                target,
                "run",
                "<label>To confirm, type <b>" + word + "</b> "
                "<input name=word required maxlength=20 size=16 autocomplete=off "
                "spellcheck=false></label>",
                "<button class=danger>Drop the data and start over</button>",
                _hidden("backup", backup),
            )
        )

    # ---- the reset ----------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def start(
        self,
        state: Binding,
        target: Target,
        backup: str,
        actor: dict[str, Any],
        *,
        save: Callable[[], Awaitable[None]] | None,
        done: Callable[[], None],
    ) -> int:
        """Record the reset (writers stop) and run it in the background."""
        assert self.store is not None  # noqa: S101 - checked by the caller
        by = str(actor.get("username") or actor.get("sub") or "admin")
        reset_id = await asyncio.to_thread(self.store.start_reset, state.id, backup, by)
        await self._audit(
            "instance_reset",
            actor,
            arguments={
                "step": "start",
                "reset_id": reset_id,
                "backup": backup,
                "old_instance": state.id,
                "url": target.url,
                "location_name": target.identity.location_name,
            },
        )
        logger.warning(
            "Reset of the data %d started by %s: from instance %s to %s at %s",
            reset_id,
            by,
            state.id,
            target.identity.location_name,
            target.url,
        )
        self.task = asyncio.create_task(
            self._run(reset_id, target, by, actor, save=save, done=done), name="xomtra-data-reset"
        )
        return reset_id

    async def _run(
        self,
        reset_id: int,
        target: Target,
        by: str,
        actor: dict[str, Any],
        *,
        save: Callable[[], Awaitable[None]] | None,
        done: Callable[[], None],
    ) -> None:
        assert self.store is not None  # noqa: S101
        result: dict[str, Any] = {}
        try:
            # The stream notices within one flush and the gate's cache.
            await asyncio.sleep(self.grace)
            result = await asyncio.to_thread(self._wipe)
            if save is not None:
                await save()
            new_id = await asyncio.to_thread(
                lambda: self.store.finish_reset(  # type: ignore[union-attr]
                    reset_id,
                    by,
                    identity=target.identity,
                    url=target.url,
                    error=None,
                    result=result,
                )
            )
        except Exception as err:
            logger.exception("Reset of the data %d failed", reset_id)
            message = f"{type(err).__name__}: {err}"[:500]
            try:
                await asyncio.to_thread(
                    lambda: self.store.finish_reset(  # type: ignore[union-attr]
                        reset_id, by, identity=None, url=None, error=message, result=result
                    )
                )
                await self._audit(
                    "instance_reset",
                    actor,
                    outcome="error",
                    error=message,
                    arguments={"step": "failed", "reset_id": reset_id},
                )
            except Exception:
                logger.exception("The failed reset %d could not be recorded", reset_id)
            return
        self.finished_at = datetime.now().astimezone()
        done()
        logger.warning("Reset of the data %d done: data now bound to %s", reset_id, new_id)
        try:
            await self._audit(
                "instance_reset",
                actor,
                arguments={
                    "step": "done",
                    "reset_id": reset_id,
                    "new_instance": new_id,
                    **{k: v for k, v in result.items() if isinstance(v, int)},
                },
            )
        except Exception:
            logger.exception("Audit of the finished reset %d not written", reset_id)

    async def interrupted(self) -> None:
        """A reset left unfinished by an earlier process is recorded as failed."""
        if self.store is None or self.running:
            return
        try:
            resets = await asyncio.to_thread(self.store.resets, 1)
            if resets and resets[0].finished_at is None:
                await asyncio.to_thread(
                    lambda: self.store.finish_reset(  # type: ignore[union-attr]
                        resets[0].id,
                        "admin",
                        identity=None,
                        url=None,
                        error="interrupted: the admin GUI restarted during the reset",
                        result={},
                    )
                )
        except InstanceStoreError as err:
            logger.warning("%s", err)

    # ---- overview of the page -------------------------------------------------------

    async def page_body(self, state: Binding | None, conflict_link: bool) -> str:
        if self.store is None or state is None:
            return "<p class=warn>The instance binding is unavailable (no database).</p>"
        await self.interrupted()
        instances, conflict, resets = await asyncio.gather(
            asyncio.to_thread(self.store.instances, 10),
            asyncio.to_thread(self.store.latest_conflict),
            asyncio.to_thread(self.store.resets, 10),
        )
        body = (
            "<p>xomtra keeps the data of one Home Assistant instance. It recognises the "
            "instance by random ids of its devices and entities, and checks it on every "
            "new connection and token.</p>"
        )
        if self.running or (resets and resets[0].finished_at is None):
            body += (
                "<meta http-equiv=refresh content=5>"
                "<p class=warn><b>The data are being dropped.</b> Nothing is written meanwhile; "
                "this page reloads until it is done (about a minute).</p>"
            )
        elif resets and resets[0].outcome == "error":
            body += (
                "<p class=bad>The last reset of the data failed.<span class=more>"
                f"<code>{e(resets[0].error)}</code></span><span class=more>The data stay bound"
                " to the old instance; part of them may be gone. Start the reset again.</span></p>"
            )
        current = next((i for i in instances if i["released_at"] is None), None)
        body += cards(
            [
                (
                    "Instance of the data",
                    (current["location_name"] or "unnamed") if current else "none",
                    "ok" if current and not state.conflict_at else "warn",
                ),
                ("Data ID", current["id"] if current else None, ""),
                ("Bound since", current["bound_at"] if current else None, ""),
                ("Last check", current["checked_at"] if current else None, ""),
            ]
        )
        if state.conflict_at and conflict:
            body += (
                "<p class='bad loud'>Another Home Assistant instance answers at the connection."
                f"<span class=more>Seen at <code>{e(conflict['url'])}</code> "
                f"({instance_name(conflict['location_name'], 'other')}) "
                f"{fmt(conflict['seen_at'])}. xomtra writes nothing "
                "new until the connection points to the instance of the data again, or until "
                "you start over with the new instance.</span></p>"
                + (
                    f"<form method=post action='{prefix()}{RESET_PATH}'>"
                    + _hidden("step", "ask")
                    + "<button>Start over with the new instance</button></form>"
                    if conflict_link
                    else ""
                )
            )
        if instances:
            body += "<h2>Instances</h2>" + table(
                ["instance", "data ID", "bound", "by", "how", "released"],
                [
                    (
                        instance_name(i["location_name"], i["id"]),
                        i["id"],
                        i["bound_at"],
                        i["bound_by"],
                        ORIGINS.get(i["origin"], i["origin"]),
                        i["released_at"],
                    )
                    for i in instances
                ],
                trusted_html={0},
            )
        if resets:
            body += "<h2>Resets of the data</h2>" + table(
                ["requested", "by", "backup", "finished", "outcome"],
                [
                    (
                        r.requested_at,
                        r.requested_by,
                        BACKUPS.get(r.backup, r.backup),
                        r.finished_at,
                        OUTCOMES.get(r.outcome or "", "running"),
                    )
                    for r in resets
                ],
            )
        return body


@dataclass
class MemoryAdminInstanceStore(MemoryInstanceStore):
    """In-memory admin store (tests)."""

    history: list[dict[str, Any]] = field(default_factory=list)
    reset_rows: list[Reset] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)

    def bind(self, identity: Identity, url: str | None, origin: Origin, by: str) -> str | None:
        was = self.bound
        found = super().bind(identity, url, origin, by)
        if self.bound is not None and self.bound is not was:
            self.history.append(self._row(self.bound))
        return found

    @staticmethod
    def _row(b: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": b["id"],
            "location_name": b.get("location_name"),
            "ha_version": None,
            "url": b.get("url"),
            "origin": b.get("origin"),
            "bound_at": None,
            "bound_by": b.get("by"),
            "checked_at": None,
            "released_at": None,
            "released_by": None,
        }

    def instances(self, limit: int = 10) -> list[dict[str, Any]]:
        return list(reversed(self.history))[:limit]

    def latest_conflict(self) -> dict[str, Any] | None:
        if self.bound is None:
            return None
        mine = [c for c in self.conflicts if c["id"] == self.bound["id"]]
        return {**mine[-1], "seen_at": None} if mine else None

    def resets(self, limit: int = 10) -> list[Reset]:
        return list(reversed(self.reset_rows))[:limit]

    def start_reset(self, old_instance: str | None, backup: str, by: str) -> int:
        if self.resetting:
            raise ResetRunningError("A reset of the data is running")
        self.resetting = True
        reset = Reset(
            len(self.reset_rows) + 1, old_instance, None, backup, None, by, None, None, None, None
        )
        self.reset_rows.append(reset)
        return reset.id

    def finish_reset(
        self,
        reset_id: int,
        by: str,
        *,
        identity: Identity | None,
        url: str | None,
        error: str | None,
        result: dict[str, Any],
    ) -> str | None:
        i = next(n for n, r in enumerate(self.reset_rows) if r.id == reset_id)
        self.resetting = False
        now = datetime.now().astimezone()
        if error is not None or identity is None:
            self.reset_rows[i] = replace(
                self.reset_rows[i], finished_at=now, outcome="error", error=error, result=result
            )
            return None
        for row in self.history:
            if row["released_at"] is None:
                row.update(released_at=now, released_by=by)
        self.bound = None
        new_id = super().bind(identity, url, "connect", by)
        assert self.bound is not None  # noqa: S101 - just bound
        self.bound["origin"] = "reset"
        self.history.append(self._row(self.bound))
        self.revoked.append(by)
        self.reset_rows[i] = replace(
            self.reset_rows[i], new_instance=new_id, finished_at=now, outcome="ok", result=result
        )
        return new_id
