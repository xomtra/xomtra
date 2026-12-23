"""Pending connectors (ADR 126 C, E; RM-043 PR 4a-1): a connector signs in pending,
without a role, with the callback of its sign-in; whoami shows only its pairing code;
it gets a role once confirmed with that code and ends unconfirmed after an hour."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import mcp.types as mt
import pytest
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.oauth_proxy.models import ClientCode
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from mcp.server.auth.provider import AuthorizationCode
from mcp.shared.auth import OAuthClientInformationFull

from xomtra_mcp import ha_auth
from xomtra_mcp.access import (
    AccessStoreError,
    DirectoryEntry,
    MemoryAccessStore,
    pairing_code,
    pairing_hash,
)
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.guard import NO_ROLE_INSTRUCTIONS, PolicyMiddleware
from xomtra_mcp.ha_auth import HomeAssistantTokenVerifier, RoleMap
from xomtra_mcp.identity import identity_from_claims
from xomtra_mcp.policy import Policy
from xomtra_testing.connectors import CALLBACK, signing_in
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha

ADMIN, READER = "xomtra.Admin", "xomtra.Reader"
MFA = {"mfa_modules": [{"id": "totp", "name": "Authenticator app", "enabled": True}]}
KEY = b"k" * 32


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        yield running


def _setup(
    fake: FakeHA, url: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[MemoryAccessStore, HomeAssistantTokenVerifier]:
    fake.results["auth/current_user"] = {
        "id": "u2",
        "name": "Petr",
        "is_owner": False,
        "is_admin": False,
        **MFA,
    }
    fake.results["auth/delete_refresh_token"] = None
    monkeypatch.setattr(ha_auth, "session_id", lambda _token: "rt-1")
    store = MemoryAccessStore()
    store.ha_user_seen("u1", "Jana", True)
    store.ha_user_seen("u2", "Petr", False)
    store.set_ha_user_role("u2", READER, "Jana")
    store.ha_directory_sync([DirectoryEntry("u1", True, True), DirectoryEntry("u2", True, False)])
    verifier = HomeAssistantTokenVerifier(
        ha_url=url,
        role_map=RoleMap(),
        store=store,
        require_mfa=True,
        cache_seconds=0,
        pairing_key=KEY,
    )
    return store, verifier


def test_the_pairing_code_is_six_digits_of_the_key_and_session() -> None:
    code = pairing_code(KEY, "rt-1")
    assert len(code) == 6
    assert code.isdigit()
    assert code == pairing_code(KEY, "rt-1")
    others = {pairing_code(KEY, f"rt-{i}") for i in range(50)}
    assert len(others) > 40  # varies with the session
    # Another key, other codes: without the key the code does not follow from the sid.
    assert (
        sum(pairing_code(b"x" * 32, f"rt-{i}") != pairing_code(KEY, f"rt-{i}") for i in range(20))
        >= 19
    )


async def test_a_sign_in_is_pending_and_shows_only_its_code(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, verifier = _setup(*fake_ha, monkeypatch)
    with signing_in():
        claims = await verifier.checked_claims(VALID_TOKEN)
    code = pairing_code(KEY, "rt-1")
    assert claims["roles"] == []
    assert claims["pairing_code"] == code
    assert "name" not in claims
    assert "preferred_username" not in claims
    row = store.rows["rt-1"]
    assert (row.state, row.role, row.callback) == ("pending", None, CALLBACK)
    assert row.pairing_hash == pairing_hash("rt-1", code)
    ident = identity_from_claims(claims, [])
    assert (ident.roles, ident.pairing_code, ident.name) == ((), code, None)
    # Confirmed in the admin GUI with the code: the next check has the owner's role.
    assert store.confirm_session("rt-1", code, READER, "ha:u2", "ha:u2") == "ok"
    claims = await verifier.user_claims(VALID_TOKEN)
    assert claims is not None
    assert claims["roles"] == [READER]
    assert "pairing_code" not in claims


@pytest.mark.parametrize(
    "callback",
    [None, "http://claude.ai/cb", "myapp://cb", "https://user@claude.ai/cb", "http://localhost/cb"],
)
async def test_no_session_without_a_supported_callback(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch, callback: str | None
) -> None:
    store, verifier = _setup(*fake_ha, monkeypatch)
    with signing_in(callback), pytest.raises(ha_auth.RefusedError):
        await verifier.checked_claims(VALID_TOKEN)
    assert store.rows == {}


async def test_a_connector_unconfirmed_for_an_hour_ends(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, verifier = _setup(*fake_ha, monkeypatch)
    with signing_in():
        await verifier.checked_claims(VALID_TOKEN)
    store.rows["rt-1"].created_at = datetime.now(UTC) - timedelta(hours=1, seconds=1)
    assert await verifier.user_claims(VALID_TOKEN) is None


async def test_a_refresh_keeps_the_pending_state(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second exchange of the same session neither confirms nor changes it."""
    store, verifier = _setup(*fake_ha, monkeypatch)
    with signing_in():
        await verifier.checked_claims(VALID_TOKEN)
    with signing_in("https://grok.com/cb"):
        claims = await verifier.checked_claims(VALID_TOKEN)
    assert claims["roles"] == []
    assert store.rows["rt-1"].callback == CALLBACK


def test_the_memory_store_refuses_like_access_session_touch() -> None:
    store = MemoryAccessStore()
    good = pairing_hash("s", "123456")
    for callback, pairing in (
        ("ftp://claude.ai/cb", good),
        ("https://claude.ai/cb", None),
        ("https://claude.ai/cb", "x" * 64),
        ("https://claude.ai/cb", good.upper()),
    ):
        with pytest.raises(AccessStoreError):
            store.session_touch("s", "ha", "u", "U", 30, callback=callback, pairing=pairing)
    row = store.session_touch(
        "s", "ha", "u", "U", 30, callback="https://claude.ai/cb", pairing=good
    )
    assert (row.state, row.role) == ("pending", None)
    legacy = store.session_touch("old", "ha", "u", "U", 30)  # an older server: never confirmable
    assert (legacy.state, legacy.role, legacy.callback, legacy.pairing_hash) == (
        "pending",
        None,
        None,
        None,
    )


def test_fresh_session_claims_win_over_the_copy_from_the_sign_in() -> None:
    signed_in = {"sub": "u2", "roles": [], "idp": "ha", "sid": "rt-1", "pairing_code": "1"}
    now = {"sub": "u2", "roles": [READER], "idp": "ha", "sid": "rt-1", "name": "Petr"}
    ident = identity_from_claims({**now, "upstream_claims": signed_in}, [])
    assert (ident.roles, ident.pairing_code) == ((READER,), None)
    # The other way round: a stale Admin copy never outlives a session without a role.
    stale = {**now, "roles": [ADMIN]}
    ident = identity_from_claims({**now, "roles": [], "upstream_claims": stale}, [])
    assert ident.roles == ()
    # Without a session id (Entra, personal tokens) the copy stays the source.
    entra: dict[str, Any] = {"tid": "t", "oid": "o", "roles": [ADMIN]}
    ident = identity_from_claims({"idp": "ha", "upstream_claims": entra}, [])
    assert ident.idp == "entra"


async def test_the_real_code_exchange_records_a_pending_connector(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """FastMCP's own exchange_authorization_code (not patched): checked_claims runs
    inside it, sees the callback of the code, records the connector pending and
    audits the sign-in with its platform, never the code."""
    fake, url = fake_ha
    _setup(fake, url, monkeypatch)
    store, audit = MemoryAccessStore(), MemoryAuditSink()
    store.ha_user_seen("u2", "Petr", False)
    store.set_ha_user_role("u2", READER, "Jana")
    store.ha_directory_sync([DirectoryEntry("u2", True, False)])
    provider = ha_auth.HomeAssistantProvider(
        base_url="https://xomtra.example.com",
        ha_url=url,
        ha_auth_url=url,
        jwt_signing_key="k" * 40,
        role_map=RoleMap(),
        store=store,
        require_mfa=True,
        audit=audit,
    )
    provider.get_routes()  # sets up FastMCP's JWT issuer, as the server does
    now = time.time()
    await provider._code_store.put(
        key="code-1",
        value=ClientCode(
            code="code-1",
            client_id="client-1",
            redirect_uri=CALLBACK,
            code_challenge="c" * 43,
            code_challenge_method="S256",
            scopes=[],
            idp_tokens={"access_token": VALID_TOKEN, "token_type": "Bearer", "expires_in": 600},
            expires_at=now + 300,
            created_at=now,
        ),
    )
    client = OAuthClientInformationFull(client_id="client-1", redirect_uris=[CALLBACK])
    code = AuthorizationCode(
        code="code-1",
        scopes=[],
        expires_at=now + 300,
        client_id="client-1",
        code_challenge="c" * 43,
        redirect_uri=CALLBACK,
        redirect_uri_provided_explicitly=True,
    )
    assert (await provider.exchange_authorization_code(client, code)).access_token
    row = store.rows["rt-1"]
    assert (row.state, row.role, row.callback) == ("pending", None, CALLBACK)
    assert ha_auth._CALLBACK.get() is None
    (record,) = [r for r in audit.records if r.tool == "connector:sign_in"]
    assert record.decision == "allowed"
    assert record.roles == []
    assert record.arguments["pending"] is True
    assert record.arguments["platform"] == "claude.ai"
    assert pairing_code(provider._verifier.pairing_key, "rt-1") not in repr(record)


def test_recorded_sessions_need_a_stable_pairing_key() -> None:
    """No random key per process: every worker derives the same code (review of #279)."""
    with pytest.raises(ValueError, match="pairing codes"):
        HomeAssistantTokenVerifier(
            ha_url="http://ha.invalid", role_map=RoleMap(), store=MemoryAccessStore()
        )
    with pytest.raises(ValueError, match="JWT signing key"):
        ha_auth._pairing_key("")
    one = ha_auth._pairing_key("k" * 40)
    assert one == ha_auth._pairing_key("k" * 40)
    assert one != ("k" * 40).encode()  # separate from the JWT key itself


async def test_a_callback_longer_than_stored_is_refused(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, verifier = _setup(*fake_ha, monkeypatch)
    with signing_in(CALLBACK + "?" + "a" * 2000), pytest.raises(ha_auth.RefusedError):
        await verifier.checked_claims(VALID_TOKEN)
    assert store.rows == {}


async def test_a_caller_without_a_role_gets_no_server_instructions() -> None:
    """B-N3: the server instructions reach only a caller with a role; a
    pending connector learns at connect time only how to get access."""
    full = mt.InitializeResult(
        protocolVersion="2025-06-18",
        capabilities=mt.ServerCapabilities(),
        serverInfo=mt.Implementation(name="xomtra", version="0"),
        instructions="core rules and answer guidelines",
    )

    async def call_next(_: Any) -> mt.InitializeResult:
        return full

    claims = {"sub": "u2", "roles": [], "idp": "ha", "sid": "rt-1", "pairing_code": "123456"}
    for ident, expected in (
        (identity_from_claims(claims, []), NO_ROLE_INSTRUCTIONS),
        (identity_from_claims({**claims, "roles": [READER], "pairing_code": None}, []), None),
    ):
        guard = PolicyMiddleware(Policy.load(None), MemoryAuditSink(), lambda i=ident: i)
        result = await guard.on_initialize(None, call_next)  # type: ignore[arg-type]
        assert result is not None
        assert result.instructions == (expected or full.instructions)


async def test_a_pending_connector_lists_and_calls_only_whoami() -> None:
    """ADR 126 C: without a role a pending connector calls whoami only; every other tool
    is refused before it runs, and the refusal is audited without the code. It lists the
    tools of a confirmed Reader (O9), never Admin's: clients keep the first tool list
    (step 0b, Grok)."""
    claims = {"sub": "u2", "roles": [], "idp": "ha", "sid": "rt-1", "pairing_code": "123456"}
    ident = identity_from_claims(claims, [])
    audit = MemoryAuditSink()
    guard = PolicyMiddleware(Policy.load(None), audit, lambda: ident)
    names = ("whoami", "server_info", "ha_overview", "query_sql", "get_findings")

    def tool(name: str) -> Tool:
        def fn() -> str:
            return name

        return Tool.from_function(fn, name=name)

    async def listed(_: Any) -> list[Tool]:
        return [tool(n) for n in names]

    listed_names = [t.name for t in await guard.on_list_tools(None, listed)]  # type: ignore[arg-type]
    assert listed_names == ["whoami", "server_info", "query_sql", "get_findings"]
    assert "ha_overview" not in listed_names  # Admin only, never shown
    ran: list[str] = []

    async def run(context: Any) -> Any:
        ran.append(context.message.name)
        return ToolResult(content="ok")

    for name in names[1:]:
        ctx = MiddlewareContext(message=mt.CallToolRequestParams(name=name, arguments={}))
        with pytest.raises(ToolError, match="Access denied"):
            await guard.on_call_tool(ctx, run)
    assert ran == []
    assert [r.decision for r in audit.records] == ["denied"] * (len(names) - 1)
    assert "123456" not in repr(audit.records)
    ctx = MiddlewareContext(message=mt.CallToolRequestParams(name="whoami", arguments={}))
    assert (await guard.on_call_tool(ctx, run)).content
    assert ran == ["whoami"]


def test_the_test_store_that_confirms_every_connector_is_pinned() -> None:
    """ConfirmingAccessStore skips the pending state: only these suites, which test the
    roles of confirmed connectors, may use it; the pending path has its own tests here
    and in hacore's test_pending_connectors_db (review of #279)."""
    here = Path(__file__).parent
    users = sorted(
        p.name for p in here.glob("test_*.py") if "ConfirmingAccessStore" in p.read_text()
    )
    assert users == [
        "test_access.py",
        "test_negative_effective_role.py",
        "test_negative_refresh_grant.py",
        "test_pending_connectors.py",
    ]


def test_the_no_role_instructions_name_the_page_of_the_admin_menu() -> None:
    """A caller without a role is sent to the page as the menu names it (ADR 132, #324)."""
    assert "page AI assistants" in NO_ROLE_INSTRUCTIONS
    assert "MCP tokens" not in NO_ROLE_INSTRUCTIONS
