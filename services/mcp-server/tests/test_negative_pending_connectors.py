"""Independent negative tests of pending connectors (ADR 126 C, E; RM-043 PR 4a-1,
xomtra#279).

Written by another session than the change (ADR 104), from ADR 126 C/E, the description
of #279 and the conditions of the reviews of #272/#274 (L1: a keyed code hash). Every
test that touches a store runs against the in-memory store and, with
``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), against the migrated audit database
through :class:`PostgresAccessStore`: the MCP server's role signs in, the admin GUI's
role confirms, as the services run it. The sign-in goes through
``HomeAssistantProvider._extract_upstream_claims`` as FastMCP calls it:

* a new connector is pending, without a role, name or any other claim than its pairing
  code; the code is never written to the audit or the log;
* without an https or loopback callback of the code exchange (also on a refresh whose
  session is gone) there is no session, the refusal is audited and HA's token revoked;
  the callback of one exchange is never seen by a concurrent request;
* a pending connector lists and calls only ``whoami``, which tells only the code, and
  gets no server instructions at either handshake (``initialize``, ``server/discover``);
  once confirmed the fresh claims win over the copy frozen at the sign-in;
* the code is six ASCII digits, bound to the session and the server's key and stable
  across restarts with the same key; a code of another session never confirms;
* after an hour, after five wrong codes or once revoked the connector gets nothing;
* the memory store refuses exactly what access.session_touch refuses.

Findings are strict xfails with ``raises=AssertionError`` (N279-n).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from mcp.server.auth.provider import TokenError

from xomtra_mcp import ha_auth
from xomtra_mcp import identity as identity_module
from xomtra_mcp import server as server_module
from xomtra_mcp.access import (
    ADMIN,
    READER,
    AccessStoreError,
    DirectoryEntry,
    MemoryAccessStore,
    PostgresAccessStore,
    pairing_code,
    pairing_hash,
)
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.guard import NO_ROLE_INSTRUCTIONS
from xomtra_mcp.ha_auth import HomeAssistantProvider, RoleMap
from xomtra_mcp.identity import identity_from_claims
from xomtra_testing.connectors import CALLBACK
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
BASE = "https://xomtra.example"
JWT_KEY = "j" * 40
KEY = ha_auth._pairing_key(JWT_KEY)  # as HomeAssistantProvider derives it
PENDING_KEYS = {"sub", "roles", "idp", "sid", "session_expires_at", "pairing_code"}
WHOAMI_KEYS = {"authenticated", "pending", "pairing_code", "message"}
USER = {"id": "u2", "name": "Petr Novák", "is_owner": False, "is_admin": False}
MFA = {"mfa_modules": [{"id": "totp", "name": "Authenticator app", "enabled": True}]}
# Tools of the authorization matrix and the arguments that reach the policy gate.
ARGS: dict[str, dict[str, Any]] = {
    "describe_entity": {"entity_id": "sensor.temp"},
    "get_timeseries": {"entity_id": "sensor.temp"},
    "query_sql": {"sql": "SELECT 1"},
}


# ---- stores ------------------------------------------------------------------------------


@dataclass
class Env:
    """The MCP server's store, the admin GUI's store and direct access to the rows."""

    kind: str
    mcp: Any
    gui: Any
    row: Callable[[str], dict[str, Any] | None]
    age: Callable[[str, timedelta], None]
    hash_read_by_gui: Callable[[str], str | None]
    rows: Callable[[], int]
    extra: dict[str, Any] = field(default_factory=dict)


def _users(gui: Any) -> None:
    gui.ha_user_seen("u1", "Jana", True)
    gui.ha_user_seen("u2", "Petr Novák", False)
    gui.set_ha_user_role("u2", READER, "test")
    gui.ha_directory_sync([DirectoryEntry("u1", True, True), DirectoryEntry("u2", True, False)])


def _memory() -> Env:
    store = MemoryAccessStore()
    _users(store)

    def row(sid: str) -> dict[str, Any] | None:
        r = store.rows.get(sid)
        if r is None:
            return None
        return {
            "state": r.state,
            "role": r.role,
            "callback": r.callback,
            "hash": r.pairing_hash,
            "revoked_at": r.revoked_at,
        }

    def age(sid: str, by: timedelta) -> None:
        store.rows[sid].created_at = datetime.now(UTC) - by

    return Env(
        "memory",
        store,
        store,
        row,
        age,
        lambda sid: store.rows[sid].pairing_hash,
        lambda: len(store.rows),
    )


@pytest.fixture
def pg() -> Iterator[Callable[[], Env]]:
    if not DSN:
        pytest.skip("needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
    psycopg2 = pytest.importorskip("psycopg2")
    extensions = pytest.importorskip("psycopg2.extensions")
    from hacore import migrations as mig

    suffix = uuid.uuid4().hex[:10]
    roles = {
        "audit_user": f"neg279_mcp_{suffix}",
        "audit_admin_user": f"neg279_gui_{suffix}",
        "ops_user": f"neg279_ops_{suffix}",
    }
    password = secrets.token_hex(16)
    name = f"neg279_{suffix}"
    su = psycopg2.connect(DSN)
    su.autocommit = True
    with su.cursor() as cur:
        for role in roles.values():
            cur.execute(f"CREATE ROLE {role} LOGIN PASSWORD %s", (password,))
        cur.execute(f"CREATE DATABASE {name}")
    with closing(psycopg2.connect(DSN, dbname=name)) as conn:
        mig.migrate(
            conn,
            mig.load("audit"),
            mig.Params({**roles, "audit_db": name}, {"audit_retention_days": 90}),
            lambda n: '"' + n.replace('"', '""') + '"',
            "test",
        )

    def dsn(role: str) -> str:
        parts = extensions.parse_dsn(DSN)
        parts.update(dbname=name, user=roles[role], password=password)
        return str(extensions.make_dsn(**parts))

    def sql(query: str, args: tuple[Any, ...] = (), *, role: str | None = None) -> list[Any]:
        target = DSN if role is None else dsn(role)
        with closing(psycopg2.connect(target, dbname=name)) as conn, conn, conn.cursor() as cur:
            cur.execute(query, args)
            return list(cur.fetchall()) if cur.description else []

    def make() -> Env:
        mcp = PostgresAccessStore(dsn("audit_user"))
        gui = PostgresAccessStore(dsn("audit_admin_user"))
        _users(gui)

        def row(sid: str) -> dict[str, Any] | None:
            rows = sql(
                "SELECT state, role, callback, pairing_hash, revoked_at FROM access.session"
                " WHERE id = %s",
                (sid,),
            )
            if not rows:
                return None
            keys = ("state", "role", "callback", "hash", "revoked_at")
            return dict(zip(keys, rows[0], strict=True))

        def age(sid: str, by: timedelta) -> None:
            sql("UPDATE access.session SET created_at = now() - %s WHERE id = %s", (by, sid))

        def hash_read_by_gui(sid: str) -> str | None:
            rows = sql(
                "SELECT pairing_hash FROM access.session WHERE id = %s",
                (sid,),
                role="audit_admin_user",
            )
            return rows[0][0] if rows else None

        return Env(
            "postgres",
            mcp,
            gui,
            row,
            age,
            hash_read_by_gui,
            lambda: int(sql("SELECT count(*) FROM access.session")[0][0]),
        )

    try:
        yield make
    finally:
        with su.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            for role in roles.values():
                cur.execute(f"DROP ROLE IF EXISTS {role}")
        su.close()


@pytest.fixture(params=["memory", "postgres"])
def env(request: pytest.FixtureRequest) -> Env:
    if request.param == "memory":
        return _memory()
    if not DSN:
        pytest.skip("needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
    make: Callable[[], Env] = request.getfixturevalue("pg")
    return make()


# ---- sign-ins ----------------------------------------------------------------------------


@dataclass
class Signer:
    provider: HomeAssistantProvider
    audit: MemoryAuditSink
    revoked: list[str]
    sid: dict[str, str]

    async def sign_in(self, sid: str, callback: str | None = CALLBACK) -> dict[str, Any]:
        """A code exchange as FastMCP makes it: the callback is in the context."""
        self.sid["now"] = sid
        # As signing_in(), without a generator: TokenError is frozen and cannot pass
        # through contextlib's throw() (its __traceback__ cannot be set).
        reset = ha_auth._CALLBACK.set(callback)
        try:
            claims = await self.provider._extract_upstream_claims(
                {"access_token": VALID_TOKEN, "refresh_token": f"ha-refresh-{sid}"}
            )
        finally:
            ha_auth._CALLBACK.reset(reset)
        if claims is None:  # setup: never the expected failure of an xfail
            raise RuntimeError("the sign-in returned no claims")
        return claims

    async def refresh(self, sid: str) -> dict[str, Any] | None:
        """A refresh: no code exchange, so no callback."""
        self.sid["now"] = sid
        return await self.provider._extract_upstream_claims({"access_token": VALID_TOKEN})

    async def request(self, sid: str) -> AccessToken | None:
        """A later request: the stored (revoked) HA token names the session."""
        return await self.provider._verifier.verify_token(f"tok:{sid}")


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        running[0].results["auth/current_user"] = {**USER, **MFA}
        yield running


def _signer(env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch) -> Signer:
    _, url = fake_ha
    holder: dict[str, str] = {}
    monkeypatch.setattr(
        ha_auth,
        "session_id",
        lambda token: token[4:] if token.startswith("tok:") else holder.get("now"),
    )
    revoked: list[str] = []

    async def revoke(_url: str, token: str) -> bool:
        revoked.append(token)
        return True

    monkeypatch.setattr(ha_auth, "revoke_ha_refresh_token", revoke)
    audit = MemoryAuditSink()
    provider = HomeAssistantProvider(
        base_url=BASE,
        ha_url=url,
        ha_auth_url=url,
        jwt_signing_key=JWT_KEY,
        role_map=RoleMap(),
        store=env.mcp,
        require_mfa=True,
        audit=audit,
    )
    provider._verifier.cache_seconds = 0
    return Signer(provider, audit, revoked, holder)


def _confirm(env: Env, sid: str, code: str, role: str = READER, by: str = "ha:u2") -> str:
    return str(env.gui.confirm_session(sid, code, role, by, by))


async def test_a_sign_in_is_pending_and_carries_only_its_code(
    env: Env,
    fake_ha: tuple[FakeHA, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    signer = _signer(env, fake_ha, monkeypatch)
    claims = await signer.sign_in("rt-a")
    code = pairing_code(KEY, "rt-a")
    assert set(claims) == PENDING_KEYS
    assert (claims["roles"], claims["pairing_code"], claims["sid"]) == ([], code, "rt-a")
    row = env.row("rt-a")
    assert row is not None
    assert (row["state"], row["role"], row["callback"]) == ("pending", None, CALLBACK)
    assert row["hash"] == pairing_hash("rt-a", code)
    ident = identity_from_claims(claims, [])
    assert (ident.roles, ident.name, ident.username, ident.pairing_code) == ((), None, None, code)
    # Every later request: the same, nothing more.
    later = await signer.request("rt-a")
    assert later is not None
    assert set(later.claims) == PENDING_KEYS
    assert later.claims["roles"] == []
    # The sign-in is audited, HA's token revoked, and the code is nowhere in the audit or log.
    (record,) = signer.audit.records
    assert record.tool == "connector:sign_in"
    assert (record.arguments["pending"], record.arguments["platform"]) == (True, "claude.ai")
    assert record.roles == []
    assert signer.revoked == ["ha-refresh-rt-a"]
    for record in signer.audit.records:
        assert code not in repr(record)
    assert code not in caplog.text


@pytest.mark.parametrize(
    "callback",
    [
        None,
        "",
        "http://claude.ai/api/mcp/auth_callback",
        "http://localhost:8080/cb",
        "https://user@claude.ai/cb",
        "https://[::1]/cb",
        "https://loopback/cb",
        "claude.ai/cb",
        "javascript:alert(1)//https://claude.ai/cb",
    ],
)
async def test_no_session_without_an_https_or_loopback_callback(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch, callback: str | None
) -> None:
    signer = _signer(env, fake_ha, monkeypatch)
    with pytest.raises(TokenError):
        await signer.sign_in("rt-b", callback)
    assert env.rows() == 0
    (record,) = signer.audit.records
    assert (record.tool, record.decision) == ("connector:sign_in", "denied")
    assert record.error
    assert signer.revoked == ["ha-refresh-rt-b"]  # HA's token does not outlive the refusal
    assert await signer.request("rt-b") is None


async def test_a_refresh_never_records_a_session(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-S11: only the code exchange records a connector (a refresh has no callback)."""
    signer = _signer(env, fake_ha, monkeypatch)
    with pytest.raises(TokenError):
        await signer.refresh("rt-gone")
    assert env.rows() == 0
    # A refresh of a pending connector keeps it as it is: pending, the same code.
    claims = await signer.sign_in("rt-c")
    before = env.row("rt-c")
    again = await signer.refresh("rt-c")
    assert again is not None
    assert (again["roles"], again["pairing_code"]) == ([], claims["pairing_code"])
    assert env.row("rt-c") == before


async def test_the_callback_of_an_exchange_stays_in_that_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, seen = asyncio.Event(), asyncio.Event()
    outside: list[str | None] = []

    async def concurrent() -> None:
        await started.wait()
        outside.append(ha_auth._CALLBACK.get())
        seen.set()

    async def exchange(self: Any, client: Any, code: Any) -> str:
        started.set()
        await seen.wait()
        raise TokenError("invalid_grant", "refused upstream")

    monkeypatch.setattr(OAuthProxy, "exchange_authorization_code", exchange)
    provider = object.__new__(HomeAssistantProvider)

    class Code:
        redirect_uri = CALLBACK

    other = asyncio.create_task(concurrent())
    with pytest.raises(TokenError):
        await provider.exchange_authorization_code(None, Code())  # type: ignore[arg-type]
    await other
    assert outside == [None]
    assert ha_auth._CALLBACK.get() is None  # reset although the exchange failed


# ---- the MCP server ------------------------------------------------------------------------


class StubData:
    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *_a, **_k: {}


def _server(monkeypatch: pytest.MonkeyPatch, token: dict[str, Any]) -> tuple[Any, MemoryAuditSink]:
    """The MCP server as a connector of an HA sign-in sees it: FastMCP's token claims are
    the verifier's fresh claims plus the copy frozen at the sign-in."""
    monkeypatch.setattr(
        server_module, "build_identity", lambda _s: identity_module.current_identity
    )
    monkeypatch.setattr(
        identity_module,
        "get_access_token",
        lambda: AccessToken(token="t", client_id="c", scopes=[], claims=dict(token)),
    )
    audit = MemoryAuditSink()
    settings = Settings(auth_mode="none", host="127.0.0.1")
    return server_module.create_server(settings, data=StubData(), audit=audit), audit  # type: ignore[arg-type]


async def test_a_pending_connector_lists_and_calls_only_whoami(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = _signer(env, fake_ha, monkeypatch)
    frozen = await signer.sign_in("rt-d")
    fresh = await signer.request("rt-d")
    assert fresh is not None
    code = pairing_code(KEY, "rt-d")
    mcp, audit = _server(monkeypatch, {**fresh.claims, "upstream_claims": frozen})
    async with Client(mcp) as client:
        # The tools of a confirmed Reader are listed (clients keep the first list, step
        # 0b), never Admin's; every call but whoami is refused below.
        listed = [t.name for t in await client.list_tools()]
        assert "whoami" in listed
        assert "ha_overview" not in listed
        who = (await client.call_tool("whoami")).structured_content
        assert who is not None
        assert set(who) == WHOAMI_KEYS
        assert (who["pending"], who["pairing_code"]) == (True, code)
        # The page of the code is named as the admin menu names it (ADR 132, #324).
        assert "page AI assistants" in who["message"]
        assert "MCP tokens" not in who["message"]
        assert "Petr" not in str(who)
        assert "u2" not in str(who)
        denied = [
            "server_info",
            "ha_overview",
            "search_catalog",
            "describe_entity",
            "list_views",
            "get_timeseries",
            "query_sql",
            "get_findings",
            "get_weekly_summary",
        ]
        for name in denied:
            with pytest.raises(ToolError):
                await client.call_tool(name, ARGS.get(name, {}))
    decisions = {r.tool: r.decision for r in audit.records}
    assert decisions.pop("whoami") == "allowed"
    assert set(decisions) == set(denied)
    assert set(decisions.values()) == {"denied"}
    for record in audit.records:
        assert record.roles == []
        assert code not in repr(record)


async def _instructions(
    env: Env,
    fake_ha: tuple[FakeHA, str],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    *,
    confirm: bool = False,
) -> str | None:
    signer = _signer(env, fake_ha, monkeypatch)
    frozen = await signer.sign_in("rt-k")
    if confirm:
        assert _confirm(env, "rt-k", frozen["pairing_code"]) == "ok"
    fresh = await signer.request("rt-k")
    if fresh is None:  # setup: never the expected failure of an xfail
        raise RuntimeError("the pending connector got no claims")
    mcp, _ = _server(monkeypatch, {**fresh.claims, "upstream_claims": frozen})
    async with Client(mcp, mode=mode) as client:  # type: ignore[arg-type]
        return client.instructions


async def test_a_pending_connector_gets_no_server_instructions_at_initialize(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-N3 over the legacy handshake (initialize)."""
    assert await _instructions(env, fake_ha, monkeypatch, "legacy") == NO_ROLE_INSTRUCTIONS
    confirmed = await _instructions(env, fake_ha, monkeypatch, "legacy", confirm=True)
    assert confirmed not in (None, NO_ROLE_INSTRUCTIONS)


# N279-2 (medium), fixed in #279: on_discover replaces the instructions too.
async def test_a_pending_connector_gets_no_server_instructions_at_discover(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-N3 over the modern handshake (server/discover), as the default client does."""
    instructions = await _instructions(env, fake_ha, monkeypatch, "auto")
    assert instructions == NO_ROLE_INSTRUCTIONS, (instructions or "")[:80]


async def test_a_confirmed_connector_gets_its_role_and_no_longer_its_code(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = _signer(env, fake_ha, monkeypatch)
    frozen = await signer.sign_in("rt-e")
    code = frozen["pairing_code"]
    assert _confirm(env, "rt-e", code) == "ok"
    fresh = await signer.request("rt-e")
    assert fresh is not None
    assert fresh.claims["roles"] == [READER]
    assert "pairing_code" not in fresh.claims
    # FastMCP still carries the copy from the sign-in (pending, with the code).
    mcp, _ = _server(monkeypatch, {**fresh.claims, "upstream_claims": frozen})
    async with Client(mcp) as client:
        who = (await client.call_tool("whoami")).structured_content
        assert who is not None
        assert "pending" not in who
        assert code not in str(who)
        assert who["roles"] == [READER]
        assert "list_views" in [t.name for t in await client.list_tools()]
    # The confirmation used the code once: the same code never confirms again.
    assert _confirm(env, "rt-e", code) == "not_pending"


# ---- the code --------------------------------------------------------------------------------


def test_the_code_is_six_ascii_digits_for_any_session_id() -> None:
    sids = [
        "",
        "x",
        "a" * 128,
        "ä€😀",
        "\x00",
        "rt:1",
        *(secrets.token_urlsafe(16) for _ in range(500)),
    ]
    for sid in sids:
        assert re.fullmatch(r"[0-9]{6}", pairing_code(KEY, sid), flags=re.ASCII), sid


def test_the_code_depends_on_the_key_and_the_session() -> None:
    sids = [f"rt-{i}" for i in range(300)]
    other = b"o" * 40
    same = sum(pairing_code(KEY, s) == pairing_code(other, s) for s in sids)
    assert same <= 3
    assert len({pairing_code(KEY, s) for s in sids}) >= 290
    # Not a function of the session id alone (anyone who knows it would know the code).
    for public in (b"", b"\x00" * 32, b"xomtra-pairing:"):
        assert sum(pairing_code(KEY, s) == pairing_code(public, s) for s in sids) <= 3


def test_no_recorded_sessions_without_a_key() -> None:
    """An empty key would make every code follow from its (public) session id."""
    with pytest.raises(ValueError, match="Pairing codes need the JWT signing key"):
        ha_auth._pairing_key("")
    for key in (None, b""):
        with pytest.raises(ValueError, match="Recorded sessions need the key of the pairing codes"):
            ha_auth.HomeAssistantTokenVerifier(
                ha_url="http://ha.invalid",
                role_map=RoleMap(),
                store=MemoryAccessStore(),
                pairing_key=key,
            )


def test_the_pairing_key_is_not_the_jwt_key() -> None:
    assert KEY not in (JWT_KEY.encode(), b"")
    assert ha_auth._pairing_key("a" * 40) != ha_auth._pairing_key("b" * 40)
    # The JWT key itself does not give the codes.
    sids = [f"rt-{i}" for i in range(100)]
    assert sum(pairing_code(KEY, s) == pairing_code(JWT_KEY.encode(), s) for s in sids) <= 2


def test_the_code_survives_a_restart_with_the_same_key(fake_ha: tuple[FakeHA, str]) -> None:
    _, url = fake_ha

    def provider(key: str) -> HomeAssistantProvider:
        return HomeAssistantProvider(
            base_url=BASE, ha_url=url, ha_auth_url=url, jwt_signing_key=key, role_map=RoleMap()
        )

    first, second, other = provider(JWT_KEY), provider(JWT_KEY), provider("p" * 40)
    assert first._verifier.pairing_key == KEY
    assert first._verifier.pairing_key == second._verifier.pairing_key
    assert first._verifier.pairing_key != other._verifier.pairing_key


async def test_the_code_of_another_session_never_confirms(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = _signer(env, fake_ha, monkeypatch)
    a = (await signer.sign_in("rt-f1"))["pairing_code"]
    b = (await signer.sign_in("rt-f2"))["pairing_code"]
    if a == b:  # pragma: no cover - one in a million
        pytest.skip("both sessions got the same code")
    assert _confirm(env, "rt-f2", a) == "wrong_code"
    assert _confirm(env, "rt-f1", b) == "wrong_code"
    for sid in ("rt-f1", "rt-f2"):
        claims = await signer.request(sid)
        assert claims is not None
        assert claims.claims["roles"] == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "N279-1 (low, kept by the author in #279, the owner decides): the stored hash "
        "is sha256('<sid>:<code>'), so the admin GUI's role and a database dump recover "
        "the code in about a second without the key (review of #274, L1)"
    ),
)
async def test_the_stored_hash_does_not_reveal_the_code_without_the_key(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = _signer(env, fake_ha, monkeypatch)
    await signer.sign_in("rt-g")
    stored = env.hash_read_by_gui("rt-g")
    if stored is None:  # setup, not the finding
        raise RuntimeError("the sign-in recorded no pairing hash")
    prefix = b"rt-g:"
    found = next(
        (
            code
            for code in (f"{n:06d}".encode() for n in range(1_000_000))
            if hashlib.sha256(prefix + code).hexdigest() == stored
        ),
        None,
    )
    assert found is None, f"the code {found!r} was recovered from the stored hash"


# ---- the end of a pending connector ----------------------------------------------------------


async def test_a_pending_connector_ends_after_an_hour(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = _signer(env, fake_ha, monkeypatch)
    code = (await signer.sign_in("rt-h"))["pairing_code"]
    env.age("rt-h", timedelta(minutes=59))
    assert await signer.request("rt-h") is not None
    env.age("rt-h", timedelta(minutes=61))
    assert await signer.request("rt-h") is None
    assert _confirm(env, "rt-h", code) == "expired"
    with pytest.raises(TokenError):
        await signer.refresh("rt-h")
    refused = [r for r in signer.audit.records if r.tool == "connector:session_refused"]
    assert refused
    assert all(code not in repr(r) for r in signer.audit.records)


async def test_five_wrong_codes_end_a_pending_connector(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = _signer(env, fake_ha, monkeypatch)
    code = (await signer.sign_in("rt-i"))["pairing_code"]
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    answers = [_confirm(env, "rt-i", wrong) for _ in range(5)]
    assert answers == ["wrong_code"] * 4 + ["revoked"]
    assert _confirm(env, "rt-i", code) == "unknown"
    assert await signer.request("rt-i") is None
    with pytest.raises(TokenError):
        await signer.refresh("rt-i")
    # A new exchange of the same session does not bring it back.
    with pytest.raises(TokenError):
        await signer.sign_in("rt-i")
    row = env.row("rt-i")
    assert row is not None
    assert (row["state"], row["role"]) == ("pending", None)
    assert row["revoked_at"] is not None


async def test_an_owner_deactivated_while_pending_gets_nothing(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = _signer(env, fake_ha, monkeypatch)
    code = (await signer.sign_in("rt-j"))["pairing_code"]
    env.gui.ha_directory_sync(
        [DirectoryEntry("u1", True, True), DirectoryEntry("u2", False, False)]
    )
    assert await signer.request("rt-j") is None
    assert _confirm(env, "rt-j", code, by="ha:u1") != "ok"


async def test_an_owner_without_a_role_while_pending_gets_only_the_code(
    env: Env, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """O279-2: the role of the owner is removed while the connector is pending. It keeps
    showing its code (no role, only whoami), but nobody can confirm it any more."""
    signer = _signer(env, fake_ha, monkeypatch)
    code = (await signer.sign_in("rt-l"))["pairing_code"]
    env.gui.set_ha_user_role("u2", None, "test")
    claims = await signer.request("rt-l")
    if claims is not None:
        assert set(claims.claims) == PENDING_KEYS
        assert claims.claims["roles"] == []
    for by in ("ha:u2", "ha:u1"):
        for role in (READER, ADMIN):
            assert _confirm(env, "rt-l", code, role, by) != "ok"
    row = env.row("rt-l")
    assert row is not None
    assert (row["state"], row["role"]) == ("pending", None)
    # A role given again later: still only the owner's own role, by the code.
    env.gui.set_ha_user_role("u2", READER, "test")
    assert _confirm(env, "rt-l", code, ADMIN, "ha:u1") != "ok"
    assert _confirm(env, "rt-l", code, READER, "ha:u2") == "ok"


# ---- the memory store is access.session_touch ------------------------------------------------


@pytest.mark.parametrize(
    ("callback", "pairing"),
    [
        (CALLBACK, pairing_hash("s", "123456")),
        ("http://127.0.0.1:33418/cb", pairing_hash("s", "123456")),
        ("http://[::1]/cb", pairing_hash("s", "123456")),
        ("", pairing_hash("s", "123456")),
        ("http://claude.ai/cb", pairing_hash("s", "123456")),
        ("https://claude.ai:0/cb", pairing_hash("s", "123456")),
        ("https://user@claude.ai/cb", pairing_hash("s", "123456")),
        (CALLBACK, ""),
        (CALLBACK, None),
        (CALLBACK, pairing_hash("s", "123456") + "\n"),
        (CALLBACK, pairing_hash("s", "123456").upper()),
        (CALLBACK, pairing_hash("s", "123456")[:-1]),
        ("https://claude.ai/" + "a" * 1982, pairing_hash("s", "123456")),
        ("https://claude.ai/" + "a" * 1983, pairing_hash("s", "123456")),
    ],
)
def test_the_memory_store_refuses_what_the_database_refuses(
    pg: Callable[[], Env], callback: str, pairing: str | None
) -> None:
    accepted = (
        callback in (CALLBACK, "http://127.0.0.1:33418/cb", "http://[::1]/cb")
        or len(callback) == 2000
    ) and pairing == pairing_hash("s", "123456")
    outcomes: list[object] = []
    for store in (_memory().mcp, pg().mcp):
        try:
            row = store.session_touch(
                "s", "ha", "u2", "Petr", 30, callback=callback, pairing=pairing
            )
        except AccessStoreError:
            outcomes.append("refused")
        else:
            outcomes.append((row.state, row.role))
    assert outcomes[0] == outcomes[1]
    assert outcomes[0] == (("pending", None) if accepted else "refused")
