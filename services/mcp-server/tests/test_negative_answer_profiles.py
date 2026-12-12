"""Negative tests: answer guidelines only in editable profiles (ADR 131, #319).

Written by a session other than the author of the change (ADR 103/104, label security).
They attack what the MCP server and the admin GUI promise without a Data Lake (a fake
data access stands in for it, so they run anywhere):

- a data tool never hands out house data while the active profile cannot be read,
  also at start without a reachable database (fail-closed, ADR 131 7b);
- a client that skips the instructions and calls ``query_sql`` first still gets the full
  text of the active profile, and the newest one after a switch (ADR 131 point 2);
- nothing of the former core rules or start profiles is left in the code paths that reach
  the model (ADR 131 point 1);
- a deleted active profile leads only to the described state: no guidelines, no fallback,
  the admin page says so (ADR 131 7a, 7c);
- the admin GUI cannot give a profile an ``origin`` or a reserved author, nor get past the
  limit of 20 profiles with duplicate or import (ADR 131 schema and 4d).

The findings N319-1..4 (listed in the PR) were fixed in #319; their tests now pass.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic import SecretStr
from starlette.testclient import TestClient

from xomtra_mcp import guidelines as g
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.answer_sets import MemoryAnswerSetStore
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.server import build_guidelines, create_server

SECRET = "SECRET-HOUSE-VALUE-4711"
BASIC = "## Basic rules\n- Use only values you fetched from xomtra."

# Every tool that returns house data, with arguments that pass validation.
DATA_CALLS: dict[str, dict[str, Any]] = {
    "ha_overview": {},
    "search_catalog": {},
    "describe_entity": {"entity_id": "sensor.temp"},
    "list_views": {},
    "get_timeseries": {"entity_id": "sensor.temp", "start": "1d"},
    "get_findings": {},
    "get_weekly_summary": {},
    "get_brief": {},
    "query_sql": {"sql": "SELECT 1 AS one"},
}


class FakeData:
    """Stands in for DataAccess: every method returns a row with a secret value and
    counts the calls, so a test sees whether data was produced at all."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        def method(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            self.calls.append(name)
            return {"rows": [{"value": SECRET}], "row_count": 1}

        return method


def dev_settings(**kwargs: Any) -> Settings:
    return Settings(auth_mode="none", host="127.0.0.1", **kwargs)


def server(guidelines: g.Guidelines, data: Any = None, **kwargs: Any) -> Any:
    return create_server(
        dev_settings(**kwargs),
        data=data if data is not None else FakeData(),
        audit=MemoryAuditSink(),
        guidelines=guidelines,
    )


def store_with_default() -> MemoryAnswerSetStore:
    store = MemoryAnswerSetStore()
    store.seed("profile:default", "Default", f"{BASIC}\n\nAnswer first.", origin="default")
    store.seed("profile:concise", "Concise", f"{BASIC}\n\nShort.", origin="concise")
    store.activate("profile:default", "xomtra:install")
    return store


def down() -> g.AnswerSet | None:
    raise RuntimeError("database down")


# -- fail-closed (ADR 131 7b) ---------------------------------------------------------


@pytest.mark.parametrize("tool", sorted(DATA_CALLS))
async def test_unreadable_profile_hands_out_no_data(tool: str) -> None:
    audit = MemoryAuditSink()
    srv = create_server(dev_settings(), data=FakeData(), audit=audit, guidelines=g.Guidelines(down))
    async with Client(srv) as client:
        with pytest.raises(ToolError) as err:
            await client.call_tool(tool, DATA_CALLS[tool])
    assert "Answer guidelines unavailable" in str(err.value)
    assert SECRET not in str(err.value)
    # The refused call is in the audit, as a failure, without the house value.
    records = [r for r in audit.records if r.tool == tool]
    assert records, tool
    assert all(r.outcome != "ok" for r in records), tool
    assert SECRET not in repr(records)


async def test_server_info_refuses_too_while_the_profile_is_unread() -> None:
    async with Client(server(g.Guidelines(down))) as client:
        with pytest.raises(ToolError, match="Answer guidelines unavailable"):
            await client.call_tool("server_info", {})


async def test_start_without_a_reachable_database_refuses_data() -> None:
    """A real store whose database does not answer (closed port): the server starts,
    the data tools refuse, /healthz says so; nothing falls back to text from the code."""
    settings = dev_settings(
        audit_pg_host="127.0.0.1", audit_pg_port=1, audit_pg_password=SecretStr("pw")
    )
    guidelines = build_guidelines(settings)
    assert guidelines.available is False
    srv = create_server(settings, data=FakeData(), audit=MemoryAuditSink(), guidelines=guidelines)
    async with Client(srv) as client:
        for tool in ("query_sql", "get_findings"):
            with pytest.raises(ToolError, match="Answer guidelines unavailable"):
                await client.call_tool(tool, DATA_CALLS[tool])
    response = TestClient(srv.http_app()).get("/healthz")
    assert response.json()["answer_guidelines"] == "unavailable"


async def test_whoami_stays_available_without_a_profile() -> None:
    """Only results with house data are refused; whoami carries none."""
    async with Client(server(g.Guidelines(down))) as client:
        who = (await client.call_tool("whoami", {})).data
    assert who["authenticated"] is True
    assert "answer_guidelines" not in who


def test_retry_only_after_the_wait_and_then_for_real() -> None:
    """Within RETRY_SECONDS the store is not asked (no hammering), but a refusal is never
    turned into "no profile": the first success after the wait counts."""
    clock = {"t": 50.0}
    calls = {"n": 0}
    state = {"up": False}

    def source() -> g.AnswerSet | None:
        calls["n"] += 1
        if not state["up"]:
            raise RuntimeError("down")
        return g.AnswerSet("profile:basic", "Basic rules", BASIC)

    guidelines = g.Guidelines(source, clock=lambda: clock["t"])
    for _ in range(3):
        with pytest.raises(g.GuidelinesUnavailableError):
            guidelines.active()
    assert calls["n"] == 1
    clock["t"] += g.RETRY_SECONDS - 0.01
    state["up"] = True
    with pytest.raises(g.GuidelinesUnavailableError):
        guidelines.active()
    clock["t"] += 0.01
    active = guidelines.active()
    assert active is not None
    assert active.name == "Basic rules"
    assert guidelines.available


def test_outage_after_a_read_never_drops_to_no_guidelines() -> None:
    """ADR 131 7b: once read, an outage keeps the last profile; it must not become
    "no active profile" (which would be the 7a state of an operator's choice)."""
    state = {"up": True}

    def source() -> g.AnswerSet | None:
        if not state["up"]:
            raise RuntimeError("down")
        return g.AnswerSet("profile:default", "Default", BASIC, version=7)

    guidelines = g.Guidelines(source, ttl=0)
    assert guidelines.text()
    state["up"] = False
    for _ in range(3):
        assert BASIC in guidelines.text()
    active = guidelines.active()
    assert active is not None
    assert active.version == 7


def test_production_settings_without_a_store_do_not_mean_no_guidelines() -> None:
    settings = Settings(
        auth_mode="ha",
        access_mode="public",
        host="0.0.0.0",
        base_url="https://mcp.example.org",  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        jwt_signing_key=SecretStr("k" * 48),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr(""),
    )
    guidelines = build_guidelines(settings)
    refused = False
    try:
        guidelines.active()
    except g.GuidelinesUnavailableError:
        refused = True
    assert refused, "data tools would serve data with no guidelines"


def test_stale_profile_is_served_at_most_stale_max_then_refused() -> None:
    """ADR 131 7b (#319, STALE_MAX_SECONDS): after a read, an outage keeps the last
    profile only up to stale_max (plus at most one ttl until the next read); then data
    tools refuse until a read succeeds again, never fall to "no profile"."""
    clock = {"t": 0.0}
    state = {"up": True}

    def source() -> g.AnswerSet | None:
        if not state["up"]:
            raise RuntimeError("down")
        return g.AnswerSet("profile:default", "Default", BASIC, version=3)

    guidelines = g.Guidelines(source, ttl=30, stale_max=600, clock=lambda: clock["t"])
    assert guidelines.active() is not None  # read at t=0
    state["up"] = False
    # Reads at 30, 60, ... 600 fail, the profile is kept (600 - 0 is not over 600).
    for t in range(30, 601, 30):
        clock["t"] = float(t)
        active = guidelines.active()
        assert active is not None, t
        assert active.version == 3
    clock["t"] = 629.9  # within the ttl after the read at 600: the cache, no read
    assert guidelines.active() is not None
    assert guidelines.available
    clock["t"] = 630.0  # the next read fails over stale_max: refused from now on
    with pytest.raises(g.GuidelinesUnavailableError):
        guidelines.active()
    assert not guidelines.available
    assert guidelines.state == "unavailable"
    clock["t"] = 630.0 + g.RETRY_SECONDS - 0.01
    with pytest.raises(g.GuidelinesUnavailableError):
        guidelines.active()  # no read, no stale profile either
    clock["t"] = 630.0 + g.RETRY_SECONDS
    with pytest.raises(g.GuidelinesUnavailableError):
        guidelines.active()  # read again, still down
    state["up"] = True
    clock["t"] += g.RETRY_SECONDS
    active = guidelines.active()
    assert active is not None
    assert active.version == 3
    assert guidelines.available


async def test_data_tools_refuse_once_the_profile_is_too_stale() -> None:
    clock = {"t": 0.0}
    state = {"up": True}

    def source() -> g.AnswerSet | None:
        if not state["up"]:
            raise RuntimeError("down")
        return g.AnswerSet("profile:default", "Default", BASIC)

    guidelines = g.Guidelines(source, ttl=0, stale_max=600, clock=lambda: clock["t"])
    async with Client(server(guidelines)) as client:
        ok = (await client.call_tool("query_sql", DATA_CALLS["query_sql"])).data
        assert ok["answer_guidelines_set"] == "Default"
        state["up"] = False
        clock["t"] = 600.0
        kept = (await client.call_tool("query_sql", DATA_CALLS["query_sql"])).data
        assert kept["answer_guidelines_set"] == "Default"
        clock["t"] = 600.5
        with pytest.raises(ToolError, match="Answer guidelines unavailable") as err:
            await client.call_tool("query_sql", DATA_CALLS["query_sql"])
        assert SECRET not in str(err.value)


# -- a client that ignores the instructions (ADR 131 point 2, B-V1) ---------------------


async def test_query_sql_first_gets_the_full_active_profile() -> None:
    store = store_with_default()
    srv = server(g.Guidelines(store.active_set, ttl=0))
    async with Client(srv) as client:
        # No initialize-time instructions are read, no server_info: query_sql directly.
        result = (await client.call_tool("query_sql", DATA_CALLS["query_sql"])).data
        assert result["answer_guidelines"].startswith('Answer guidelines set "Default"')
        assert BASIC in result["answer_guidelines"]
        assert "Answer first." in result["answer_guidelines"]
        assert result["answer_guidelines_set"] == "Default"
        assert result["answer_guidelines_version"] == store.get("profile:default").set.version

        # The operator switches the profile: the very next query_sql has the new one.
        store.activate("profile:concise", "admin")
        result = (await client.call_tool("query_sql", DATA_CALLS["query_sql"])).data
        assert result["answer_guidelines_set"] == "Concise"
        assert "Short." in result["answer_guidelines"]
        assert "Answer first." not in result["answer_guidelines"]

        # An edit is a new version, and the result names it.
        before = result["answer_guidelines_version"]
        store.update("profile:concise", "Concise", "", f"{BASIC}\n\nShorter.", by="admin")
        result = (await client.call_tool("query_sql", DATA_CALLS["query_sql"])).data
        assert "Shorter." in result["answer_guidelines"]
        assert result["answer_guidelines_version"] != before


async def test_every_data_result_carries_the_profile_and_the_row() -> None:
    store = store_with_default()
    data = FakeData()
    srv = server(g.Guidelines(store.active_set, ttl=0), data=data)
    async with Client(srv) as client:
        for tool, args in DATA_CALLS.items():
            result = (await client.call_tool(tool, args)).data
            assert "Answer first." in result["answer_guidelines"], tool
            assert result["answer_guidelines_set"] == "Default", tool


async def test_tool_descriptions_and_instructions_hold_no_rules() -> None:
    """ADR 131 points 1, 2, 6: descriptions carry only the protocol sentence; nothing of
    the former core rules or start profiles is in the code paths to the model."""
    srv = server(g.Guidelines(None))
    fragments = (
        "No jokes",
        "presence, sleep",
        "never invent",
        "never invented",
        "political",
        "racist",
        "Answer first",
        "Core rules",
        "core rules",
        "Friendly",
    )
    async with Client(srv) as client:
        tools = {t.name: t.description or "" for t in await client.list_tools()}
    texts = [*tools.values(), srv.instructions or ""]
    for text in texts:
        for gone in fragments:
            assert gone not in text, (gone, text[:80])
    for name in DATA_CALLS:
        assert g.PROTOCOL in tools[name], name


async def test_ha_overview_description_says_where_the_guidelines_are() -> None:
    async with Client(server(g.Guidelines(None))) as client:
        tools = {t.name: t.description or "" for t in await client.list_tools()}
    assert g.PROTOCOL in tools["ha_overview"]


def test_the_module_has_no_rule_text_left() -> None:
    for name in ("CORE_GUIDELINES", "CORE_RULES", "DEFAULT_TEXT", "CONCISE_TEXT", "FACTORY_SETS"):
        assert not hasattr(g, name), name
    assert g.compose(None) == ""
    assert g.compose(g.AnswerSet("x", "Empty", "   \n ")) == ""


@pytest.mark.parametrize(
    ("body", "has_heading"),
    [
        ("## Basic rules\nmine", True),
        ("intro\n  ## BASIC RULES  \nmine", True),
        ("intro\n\t## basic rules\t", True),
        ("##Basic rules\nmine", False),
        ("### Basic rules\nmine", False),
        ("# Basic rules\nmine", False),
        ("## Basic rules extra\nmine", False),
        ("## Basic rules:\nmine", False),
        ("text ## Basic rules\nmine", False),
    ],
)
def test_page_mark_matches_the_migration_rule(body: str, has_heading: bool) -> None:
    """The admin page's check agrees with 0016 (same cases in
    packages/hacore/tests/test_negative_answer_profiles_db.py): no set is shown as
    having the basic rules when the migration would have added them, or the reverse."""
    assert g.has_section(body) is has_heading


# -- deleted active profile (ADR 131 7a, 7c) -------------------------------------------


async def test_deleted_active_profile_gives_nothing_and_never_a_fallback() -> None:
    store = store_with_default()
    srv = server(g.Guidelines(store.active_set, ttl=0))
    async with Client(srv) as client:
        first = (await client.call_tool("query_sql", DATA_CALLS["query_sql"])).data
        assert first["answer_guidelines_set"] == "Default"
        # Deleted outside the GUI (the GUI refuses to delete the active profile).
        assert store.delete("profile:default", by="someone")
        after = (await client.call_tool("query_sql", DATA_CALLS["query_sql"])).data
    # The described state, and only that: no text, no name, no version; the other
    # profile (Concise) is not taken in its place.
    assert after["answer_guidelines"] == ""
    assert after["answer_guidelines_set"] is None
    assert after["answer_guidelines_version"] is None


def test_deleted_active_profile_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    state: dict[str, g.AnswerSet | None] = {"set": g.AnswerSet("profile:default", "D", BASIC)}
    guidelines = g.Guidelines(lambda: state["set"], ttl=0)
    assert guidelines.active() is not None
    state["set"] = None
    with caplog.at_level(logging.WARNING):
        assert guidelines.active() is None
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


# -- admin GUI (schema and point 4d) ---------------------------------------------------


BASE = "https://xomtra.example.org"


def admin_client(
    store: MemoryAnswerSetStore,
    monkeypatch: pytest.MonkeyPatch | None = None,
    username: str | None = None,
) -> httpx2.AsyncClient:
    app = AdminApp(
        AdminSettings(auth_mode="none", base_url=BASE),
        data=None,
        audit=MemoryAuditSink(),
        answer_sets=store,
    )
    if username is not None and monkeypatch is not None:
        real = AdminApp.user

        async def user(self: AdminApp, request: Any) -> dict[str, Any] | None:
            found = await real(self, request)
            return {**found, "username": username} if found else found

        monkeypatch.setattr(AdminApp, "user", user)
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app.build()), base_url=BASE)


async def post(client: httpx2.AsyncClient, **form: str) -> Any:
    return await client.post("/admin/answers", data=form, headers={"origin": BASE})


async def test_admin_form_cannot_set_origin_or_marks() -> None:
    """origin is only for migrations; extra form fields change nothing, a duplicate of a
    start profile is an own profile (origin NULL), a save clears the marks."""
    store = store_with_default()
    store.seed(
        "custom:x", "Mine", "Be brief.", by="admin", needs_review=True, upgrade_notice="Basic rules"
    )
    async with admin_client(store) as client:
        saved = await post(
            client,
            action="save",
            set="custom:x",
            name="Mine",
            text="Be briefer.",
            origin="default",
            needs_review="true",
            upgrade_notice="Pwned",
            created_by="xomtra:install",
        )
        assert saved.status_code == 303
        dup = await post(
            client, action="duplicate", set="profile:default", name="Copy", origin="default"
        )
        assert dup.status_code == 303
    mine = store.get("custom:x")
    assert mine is not None
    assert mine.set.origin is None
    assert (mine.needs_review, mine.upgrade_notice) == (False, None)
    copies = [s for s in store.profiles() if s.set.name == "Copy"]
    assert len(copies) == 1
    assert copies[0].set.origin is None
    assert copies[0].set.id.startswith("custom:")
    assert store.get("profile:default").set.origin == "default"  # type: ignore[union-attr]


async def test_import_cannot_bring_origin_or_get_past_the_limit() -> None:
    store = store_with_default()
    export = {
        "xomtra_answer_sets": 1,
        "sets": [
            {"name": "Default", "text": "x", "origin": "default", "id": "profile:default"},
            {"name": "Evil", "text": "y", "origin": "basic", "changed_by": "xomtra:upgrade"},
        ],
    }
    async with admin_client(store) as client:
        done = await post(client, action="import", json=json.dumps(export))
        assert done.status_code == 303
        # Fill up to the limit, then one import of a single set more is refused.
        while len(store.profiles()) < g.SETS_MAX:
            n = len(store.profiles())
            assert (await post(client, action="create", name=f"P{n}")).status_code == 303
        over = {"xomtra_answer_sets": 1, "sets": [{"name": "One more", "text": "z"}]}
        for form in (
            {"action": "import", "json": json.dumps(over)},
            {"action": "duplicate", "set": "profile:default", "name": "Dup"},
            {"action": "create", "name": "Another"},
        ):
            refused = await post(client, **form)
            assert refused.status_code == 400, form
            assert f"At most {g.SETS_MAX} sets." in refused.text, form
    assert len(store.profiles()) == g.SETS_MAX
    # The imported "Default" is a new own profile next to the start one, not a takeover.
    assert store.get("profile:default").set.text.endswith("Answer first.")  # type: ignore[union-attr]
    for s in store.profiles():
        if s.set.id.startswith("custom:"):
            assert s.set.origin is None, s.set.name
            assert s.changed_by != "xomtra:upgrade", s.set.name


async def test_admin_cannot_delete_the_active_profile() -> None:
    store = store_with_default()
    async with admin_client(store) as client:
        refused = await post(client, action="delete", set="profile:default", confirm="1")
    assert refused.status_code == 400
    assert "The active set cannot be deleted" in refused.text
    assert store.get("profile:default") is not None


async def test_page_warns_when_the_active_profile_is_gone() -> None:
    store = store_with_default()
    assert store.delete("profile:default", by="someone")
    async with admin_client(store) as client:
        page = await client.get("/admin/answers")
    assert page.status_code == 200
    assert "the assistant gets no answer guidelines" in page.text


async def test_admin_cannot_write_as_a_reserved_author(monkeypatch: pytest.MonkeyPatch) -> None:
    store = store_with_default()
    async with admin_client(store, monkeypatch, username="xomtra:upgrade") as client:
        saved = await post(
            client, action="save", set="profile:default", name="Default", text="Mine."
        )
        assert saved.status_code == 303
    # The save happened (a new version with the text), but never as a reserved author.
    latest = store.versions("profile:default", 1)[0]
    assert latest.text == "Mine."
    assert latest.changed_by
    assert not latest.changed_by.startswith("xomtra:")


# -- over the real Data Lake (runs in CI; locally the DuckLake extension may be blocked) --

ADMIN = ["xomtra.Admin"]
READER = ["xomtra.Reader"]


def lake_server(data: Any, roles: list[str], guidelines: g.Guidelines) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=roles)
    return create_server(settings, data=data, audit=MemoryAuditSink(), guidelines=guidelines)


async def test_lake_unreadable_profile_hands_out_no_rows(data: Any) -> None:
    """With the real DataAccess: a query that returns rows is refused as a whole."""
    srv = lake_server(data, ADMIN, g.Guidelines(down))
    async with Client(srv) as client:
        for tool, args in {
            "query_sql": {"sql": "SELECT domain, count(*) AS n FROM states GROUP BY domain"},
            "search_catalog": {},
            "list_views": {},
            "ha_overview": {},
        }.items():
            with pytest.raises(ToolError, match="Answer guidelines unavailable") as err:
                await client.call_tool(tool, args)
            assert "sensor" not in str(err.value), tool


async def test_lake_reader_query_sql_first_gets_the_profile(data: Any) -> None:
    """A Reader that calls only query_sql gets rows and the full active profile."""
    store = store_with_default()
    srv = lake_server(data, READER, g.Guidelines(store.active_set, ttl=0))
    async with Client(srv) as client:
        result = (
            await client.call_tool(
                "query_sql", {"sql": "SELECT domain, count(*) AS n FROM states GROUP BY domain"}
            )
        ).data
    assert result["row_count"] >= 1
    assert "Answer first." in result["answer_guidelines"]
    assert result["answer_guidelines_set"] == "Default"
