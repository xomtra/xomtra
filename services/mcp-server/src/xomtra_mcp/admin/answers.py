"""Admin page MCP Guardrails (/answers): the answer guidelines profiles (ADR 090, 131).

Every profile is kept in the audit database with its history and can be edited,
renamed, duplicated and deleted; the start profiles Default, Concise and Basic rules too
(a migration creates them, ``origin``). Nothing is fixed in the code. One profile is
active for the installation; the MCP server reads it for every result with house data
(cache 30 s). No active profile means no guidelines. The page warns about a profile
without the section ``## Basic rules``, one a migration could not extend
(``needs_review``) and one a migration extended (``upgrade_notice``). User text is
always escaped and sits in ``<textarea>``, ``<pre>`` or ``<bdi>``, which the GUI
translation leaves alone.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from xomtra_mcp.admin.html import e, fmt, page, table
from xomtra_mcp.admin.view import prefix
from xomtra_mcp.answer_sets import AnswerSetStore, AnswerSetStoreError, StoredSet
from xomtra_mcp.audit import AuditError
from xomtra_mcp.guidelines import (
    DESCRIPTION_MAX,
    NAME_MAX,
    SETS_MAX,
    TEXT_MAX,
    AnswerSet,
    check_set,
    clean_text,
    compose,
    has_section,
)

TITLE = "MCP Guardrails"
EXPORT_FORMAT = 1
# A form with a whole set (8,000 characters, percent-encoded) or an import of 20 sets.
FORM_LIMIT = 1_000_000

Audit = Callable[..., Awaitable[None]]
Form = Callable[..., Awaitable[dict[str, str]]]


class RefusedError(ValueError):
    """A request the page refuses with a message (400)."""


def _name(answer_set: AnswerSet) -> str:
    # Every name is user text, the start profiles' too (ADR 131).
    return f"<bdi>{e(answer_set.name)}</bdi>"


def _author(by: str | None) -> str:
    # Migrations write as xomtra:install and xomtra:upgrade (ADR 131, reserved names).
    return "xomtra" if by and by.startswith("xomtra:") else (by or "")


def _hidden(name: str, value: str) -> str:
    return f"<input type=hidden name={name} value='{e(value)}'>"


def _post(action: str, fields: str, button: str, cls: str = "filters") -> str:
    return (
        f"<form class={cls} method=post action='{prefix()}/answers'>"
        f"{_hidden('action', action)}{fields}{button}</form>"
    )


class AnswersPage:
    def __init__(self, store: AnswerSetStore | None, audit: Audit, form: Form) -> None:
        self.store = store
        self._audit = audit
        self._form = form

    # ---- reading ----------------------------------------------------------------

    def _load(self) -> tuple[list[StoredSet], str | None]:
        """The profiles and the active one (None: none, or it was deleted: the
        assistant gets no guidelines, ADR 131 7a)."""
        assert self.store is not None  # noqa: S101 - checked by the callers
        profiles = self.store.profiles()
        active = self.store.active()
        active_id = active.set_id if active else None
        if all(s.set.id != active_id for s in profiles):
            active_id = None
        return profiles, active_id

    @staticmethod
    def _stored(profiles: list[StoredSet], set_id: str | None) -> StoredSet | None:
        return next((s for s in profiles if s.set.id == set_id), None)

    def _find(self, profiles: list[StoredSet], set_id: str | None) -> AnswerSet | None:
        found = self._stored(profiles, set_id)
        return found.set if found else None

    # ---- page -------------------------------------------------------------------

    async def show(
        self,
        request: Request,
        user: dict[str, Any],
        *,
        note: str = "",
        status_code: int = 200,
        selected: str | None = None,
        draft: AnswerSet | None = None,
        preview: AnswerSet | None = None,
    ) -> Response:
        username = user.get("username")
        if self.store is None:
            body = "<p class=warn>The audit database is not configured for the admin GUI.</p>"
            return HTMLResponse(page(TITLE, body, username))
        try:
            profiles, active_id = await asyncio.to_thread(self._load)
            chosen = selected or request.query_params.get("set") or active_id
            current = self._stored(profiles, chosen) or self._stored(profiles, active_id)
            if current is None and profiles:
                current = profiles[0]
            versions = (
                await asyncio.to_thread(self.store.versions, current.set.id, 30)
                if current is not None
                else []
            )
            activations = await asyncio.to_thread(self.store.activations, 20)
        except AnswerSetStoreError:
            body = "<p class=bad>The answer sets store is unavailable.</p>"
            return HTMLResponse(page(TITLE, body, username), 503)
        body = note + self._intro(active_id)
        body += self._sets(profiles, active_id, current.set.id if current else None)
        if current is not None:
            body += self._editor(current, draft, active_id, len(profiles))
        if preview is not None:
            composed = compose(preview) or "(nothing: the assistant gets no guidelines)"
            body += f"<h3>Preview: what the assistant gets</h3><pre class=set>{e(composed)}</pre>"
        if current is not None and versions:
            body += self._versions(current.set, versions)
        body += self._activations(activations, profiles) + self._transfer(len(profiles))
        return HTMLResponse(page(TITLE, body, username), status_code)

    @staticmethod
    def _intro(active_id: str | None) -> str:
        none = (
            "<p class=bad>No set is active: the assistant gets no answer guidelines. "
            "Activate one below.</p>"
            if active_id is None
            else ""
        )
        return none + (
            "<p class=warn><strong>Style and rules of the answers</strong>"
            "<span class=more>"
            "The assistant follows the active set below and nothing else from xomtra; "
            "no rules are fixed in the code. Every set can be edited, duplicated or "
            "deleted, the start sets Default, Concise and Basic rules too. A change "
            "applies within 30 seconds, without a restart."
            "</span><span class=more>"
            "The section ## Basic rules holds what earlier releases sent as fixed core "
            "rules (no jokes about accidents or threats to life and health, nothing "
            "discriminating, no conclusions about people, only fetched values, xomtra only "
            "reads). A set without it is marked, nothing is stopped."
            "</span></p>"
            "<p class=muted>xomtra gives the assistant the active set with every result "
            "that carries house data; nothing comes from xomtra.com. The sets are "
            "guidance for the assistant, not a security boundary: roles, hidden entities, "
            "read only access and the audit are enforced by xomtra itself. The texts of the "
            "start sets are in the documentation (answer-profiles.md).</p>"
        )

    @staticmethod
    def _marks(stored: StoredSet) -> str:
        marks = []
        if not has_section(stored.set.text):
            marks.append("<span class=badge>no basic rules</span>")
        if stored.needs_review:
            marks.append("<span class=badge>review</span>")
        if stored.upgrade_notice:
            marks.append("<span class=badge>extended by update</span>")
        return " ".join(marks)

    def _sets(self, profiles: list[StoredSet], active_id: str | None, shown: str | None) -> str:
        rows = []
        for stored in profiles:
            answer_set = stored.set
            is_active = answer_set.id == active_id
            name = _name(answer_set)
            if is_active:
                name += " <span class=badge>active</span>"
            open_link = (
                "shown below"
                if answer_set.id == shown
                else f"<a href='{prefix()}/answers?set={e(answer_set.id)}'>Open</a>"
            )
            activate = (
                ""
                if is_active
                else _post("activate", _hidden("set", answer_set.id), "<button>Activate</button>")
            )
            rows.append(
                [
                    name,
                    "start set" if answer_set.origin else "own",
                    f"<bdi>{e(answer_set.description)}</bdi>",
                    len(answer_set.text),
                    self._marks(stored),
                    f"{fmt(stored.changed_at)}<br>{e(_author(stored.changed_by))}",
                    open_link,
                    activate,
                ]
            )
        new = _post(
            "create",
            f"<input name=name required maxlength={NAME_MAX} placeholder='name of a new set'>",
            "<button>New empty set</button>",
        )
        return (
            "<h2>Sets</h2>"
            + table(
                ["set", "kind", "description", "characters", "marks", "changed", "", ""],
                rows,
                {3},
                trusted_html={0, 2, 4, 5, 6, 7},
            )
            + (new if len(profiles) < SETS_MAX else f"<p class=muted>At most {SETS_MAX} sets.</p>")
        )

    def _editor(
        self, stored: StoredSet, draft: AnswerSet | None, active_id: str | None, count: int
    ) -> str:
        current = draft or stored.set
        head = f"<h2>{_name(current)}</h2>"
        notes = ""
        if stored.upgrade_notice:
            notes += (
                "<p class=warn>A new release of xomtra added the section "
                f"<bdi>{e(stored.upgrade_notice)}</bdi> to this set as a new version. "
                "Compare it in the history below; Restore undoes it.</p>"
                + _post("dismiss", _hidden("set", stored.set.id), "<button>Hide notice</button>")
            )
        if stored.needs_review:
            notes += (
                "<p class=warn>A new release of xomtra could not add a section to this set "
                f"within {TEXT_MAX} characters. Shorten it and add what you need from "
                "answer-profiles.md.</p>"
            )
        if not has_section(current.text):
            notes += (
                "<p class=muted>This set has no section ## Basic rules. That is allowed; "
                "the assistant then gets only what the set says.</p>"
            )
        copy_name = f"{current.name} (copy)"[:NAME_MAX]
        duplicate = (
            _post(
                "duplicate",
                _hidden("set", current.id)
                + f"<input name=name required maxlength={NAME_MAX} value='{e(copy_name)}'>",
                "<button>Duplicate</button>",
            )
            if count < SETS_MAX
            else f"<p class=muted>At most {SETS_MAX} sets.</p>"
        )
        edit = (
            f"<form class=set method=post action='{prefix()}/answers'>"
            + _hidden("set", current.id)
            + "<label>name <input name=name required "
            f"maxlength={NAME_MAX} value='{e(current.name)}'></label>"
            + f"<input name=description maxlength={DESCRIPTION_MAX} "
            f"value='{e(current.description)}' placeholder='description (optional)'>"
            + f"<textarea class=set name=text maxlength={TEXT_MAX}>{e(current.text)}</textarea>"
            + f"<span class=muted>At most {TEXT_MAX} characters, plain text. Write it in "
            "English or in your language; the assistant answers in the user's language. "
            "The assistant gets exactly this text, nothing is added.</span>"
            + "<div><button name=action value=save>Save</button> "
            "<button name=action value=preview>Preview</button></div></form>"
        )
        delete = (
            ""
            if current.id == active_id
            else _post(
                "delete",
                _hidden("set", current.id)
                + "<label><input type=checkbox name=confirm value=1 required> delete this set"
                "</label>",
                "<button class=danger>Delete</button>",
            )
        )
        return head + notes + edit + duplicate + delete

    @staticmethod
    def _versions(current: AnswerSet, versions: list[Any]) -> str:
        rows = [
            [
                v.changed_at,
                _author(v.changed_by),
                f"<bdi>{e(v.name)}</bdi>",
                len(v.text),
                _post(
                    "restore",
                    _hidden("set", current.id) + _hidden("version", str(v.id)),
                    "<button value=reset>Restore</button>",
                )
                if i
                else "current",
            ]
            for i, v in enumerate(versions)
        ]
        return "<h2>History of this set</h2>" + table(
            ["when", "by", "name", "characters", ""], rows, {3}, trusted_html={2, 4}
        )

    def _activations(self, activations: list[Any], profiles: list[StoredSet]) -> str:
        if not activations:
            return ""
        rows = []
        for a in activations:
            found = self._find(profiles, a.set_id)
            if found:
                name = _name(found)
            elif a.set_id.startswith("factory:"):
                name = "former built-in set"
            else:
                name = "deleted set"
            rows.append([a.changed_at, _author(a.changed_by), name])
        return "<h2>Activations</h2>" + table(["when", "by", "set"], rows, trusted_html={2})

    @staticmethod
    def _transfer(count: int) -> str:
        imp = (
            _post(
                "import",
                "<textarea class='set import' name=json required "
                'placeholder=\'{"xomtra_answer_sets": 1, "sets": [...]}\'></textarea>',
                "<div><button>Import as new sets</button></div>",
                "set",
            )
            if count < SETS_MAX
            else ""
        )
        return (
            "<h2>Export and import</h2>"
            f"<p><a href='{prefix()}/answers/export'>Download all sets (JSON)</a></p>" + imp
        )

    # ---- changes ----------------------------------------------------------------

    async def post(self, request: Request, user: dict[str, Any]) -> Response:
        if self.store is None:
            return Response(status_code=404)
        form = await self._form(request, FORM_LIMIT)
        action = form.get("action", "")
        by = user.get("username")
        if by and by.startswith("xomtra:"):
            by = f"user {by}"  # xomtra:install and xomtra:upgrade are migrations (ADR 131)
        try:
            if action == "preview":
                draft = self._draft(form)
                return await self.show(
                    request, user, selected=form.get("set"), draft=draft, preview=draft
                )
            selected = await asyncio.to_thread(self._apply, action, form, by)
            await self._audit(
                f"answers_{action}",
                user,
                arguments={k: v for k, v in form.items() if k in ("set", "name", "version")},
            )
        except RefusedError as err:
            set_id = form.get("set", "")
            # A refused edit keeps what was typed, so nothing is lost.
            kept = (
                AnswerSet(
                    set_id, form.get("name", ""), form.get("text", ""), form.get("description", "")
                )
                if action in ("save", "preview")
                else None
            )
            return await self.show(
                request,
                user,
                note=f"<p class=bad>{e(err)}</p>",
                status_code=400,
                selected=form.get("set"),
                draft=kept,
            )
        except (AnswerSetStoreError, AuditError):
            return await self.show(
                request,
                user,
                note="<p class=bad>Not saved: the answer sets store or audit is unavailable.</p>",
                status_code=503,
            )
        target = f"?set={selected}" if selected else ""
        return RedirectResponse(f"{prefix()}/answers{target}", status_code=303)

    def _draft(self, form: dict[str, str]) -> AnswerSet:
        set_id = form.get("set", "")
        name, description = form.get("name", ""), form.get("description", "")
        text = clean_text(form.get("text", ""))
        problems = check_set(name, description, text)
        if problems:
            raise RefusedError(" ".join(problems))
        return AnswerSet(set_id, name, text, description)

    def _unique(self, name: str, profiles: list[StoredSet], own: str | None = None) -> None:
        taken = {s.set.name.lower() for s in profiles if s.set.id != own}
        if name.lower() in taken:
            raise RefusedError(f"A set called {name} exists already.")

    def _apply(self, action: str, form: dict[str, str], by: str | None) -> str | None:  # noqa: PLR0911, PLR0912 - one branch per action
        assert self.store is not None  # noqa: S101 - checked by the caller
        profiles, active_id = self._load()
        set_id = form.get("set", "")
        found = self._find(profiles, set_id)
        if action == "activate":
            if found is None:
                raise RefusedError("Unknown set.")
            self.store.activate(set_id, by)
            return set_id
        if action in ("create", "duplicate", "import") and len(profiles) >= SETS_MAX:
            raise RefusedError(f"At most {SETS_MAX} sets.")
        if action == "create":
            name = form.get("name", "")
            if problems := check_set(name, "", ""):
                raise RefusedError(" ".join(problems))
            self._unique(name, profiles)
            return self.store.create(name, "", "", by=by)
        if action == "duplicate":
            if found is None:
                raise RefusedError("Unknown set.")
            name = form.get("name", "")
            if problems := check_set(name, found.description, found.text):
                raise RefusedError(" ".join(problems))
            self._unique(name, profiles)
            return self.store.create(name, found.description, found.text, by=by)
        if action in ("save", "delete", "restore", "dismiss") and found is None:
            raise RefusedError("Unknown set.")
        if action == "dismiss":
            self.store.dismiss_notice(set_id)
            return set_id
        if action == "save":
            draft = self._draft(form)
            self._unique(draft.name, profiles, own=set_id)
            self.store.update(set_id, draft.name, draft.description, draft.text, by=by)
            return set_id
        if action == "delete":
            if set_id == active_id:
                raise RefusedError("The active set cannot be deleted; activate another one first.")
            if form.get("confirm") != "1":
                raise RefusedError("Tick the box to confirm.")
            self.store.delete(set_id, by)
            return None
        if action == "restore":
            versions = {str(v.id): v for v in self.store.versions(set_id, 1000)}
            version = versions.get(form.get("version", ""))
            if version is None:
                raise RefusedError("Unknown version.")
            self._unique(version.name, profiles, own=set_id)
            self.store.update(set_id, version.name, version.description, version.text, by=by)
            return set_id
        if action == "import":
            return self._import(form.get("json", ""), profiles, by)
        raise RefusedError("Unknown action.")

    def _import(self, raw: str, profiles: list[StoredSet], by: str | None) -> str | None:
        assert self.store is not None  # noqa: S101 - checked by the caller
        try:
            data = json.loads(raw)
        except ValueError as err:
            raise RefusedError("Not valid JSON.") from err
        if not isinstance(data, dict) or data.get("xomtra_answer_sets") != EXPORT_FORMAT:
            raise RefusedError("Not an export of xomtra answer sets.")
        sets = data.get("sets")
        if not isinstance(sets, list):
            raise RefusedError("Not an export of xomtra answer sets.")
        if len(profiles) + len(sets) > SETS_MAX:
            raise RefusedError(f"At most {SETS_MAX} sets.")
        names = {s.set.name.lower() for s in profiles}
        parsed = []
        for item in sets:
            if not isinstance(item, dict):
                raise RefusedError("Not an export of xomtra answer sets.")
            name = str(item.get("name", "")).strip()
            description = str(item.get("description", "")).strip()
            text = clean_text(str(item.get("text", "")))
            base, n = name, 2
            while name.lower() in names:
                suffix = f" ({n})"
                name, n = base[: NAME_MAX - len(suffix)] + suffix, n + 1
            if problems := check_set(name, description, text):
                raise RefusedError(f"{base}: " + " ".join(problems))
            names.add(name.lower())
            parsed.append((name, description, text))
        last = None
        for name, description, text in parsed:
            last = self.store.create(name, description, text, by=by)
        return last

    async def export(self, _: Request, user: dict[str, Any]) -> Response:
        if self.store is None:
            return Response(status_code=404)
        try:
            profiles, active_id = await asyncio.to_thread(self._load)
        except AnswerSetStoreError:
            return Response("The answer sets store is unavailable.", status_code=503)
        active = self._find(profiles, active_id)
        body = {
            "xomtra_answer_sets": EXPORT_FORMAT,
            "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "active": active.name if active else None,
            "sets": [
                {"name": s.set.name, "description": s.set.description, "text": s.set.text}
                for s in profiles
            ],
        }
        return Response(
            json.dumps(body, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="xomtra-answer-sets.json"'},
        )
