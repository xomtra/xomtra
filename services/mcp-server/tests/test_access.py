"""Sign-in with Home Assistant (ADR 053) and the local access mode with personal tokens
(ADR 056/059): configuration, verifiers, MCP endpoint and the Claude Desktop bridge."""

import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
import zipfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from fastmcp.server.auth import TokenVerificationError
from mcp.server.auth.provider import TokenError
from pydantic import SecretStr, ValidationError

from xomtra_mcp import desktop, ha_auth
from xomtra_mcp.access import (
    DIRECTORY_FRESH,
    NO_DIRECTORY_SESSION_DAYS,
    SETUP_CODE,
    AccessStoreError,
    DirectoryEntry,
    EntraUser,
    LastAdminError,
    MemoryAccessStore,
    PostgresAccessStore,
    RoleChangeRefused,
    SessionInfo,
    expiry_warning,
    pairing_hash,
    session_ends,
)
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.ha_auth import (
    DEFAULT_ROLE_MAP,
    HAUser,
    HomeAssistantProvider,
    HomeAssistantTokenVerifier,
    RoleMap,
    roles_for,
    session_id,
)
from xomtra_mcp.identity import identity_from_claims
from xomtra_mcp.platforms import callback_platform
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import build_auth, create_server
from xomtra_mcp.tokens import (
    MemoryTokenStore,
    PersonalTokenVerifier,
    TokenStoreError,
    expiry,
    token_hash,
)
from xomtra_testing.connectors import ConfirmingAccessStore, signing_in
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha
from xomtra_testing.roles import give_role

BASE = "https://xomtra.example.org"
AUDIT = {"audit_pg_host": "postgres", "audit_pg_password": SecretStr("pw")}
ADMIN_USER = {"id": "u1", "name": "Jana", "is_owner": False, "is_admin": True}
PLAIN_USER = {"id": "u2", "name": "Petr", "is_owner": False, "is_admin": False}


@pytest.fixture(autouse=True)
def _connector_sign_in() -> Iterator[None]:
    """Sign-ins as through the code exchange, with its callback (PR 4a-1)."""
    with signing_in():
        yield


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        yield running


# ---- roles ---------------------------------------------------------------------------


def test_role_map_parse() -> None:
    assert RoleMap.parse("admin=xomtra.Admin,user=") == RoleMap()
    assert RoleMap.parse(DEFAULT_ROLE_MAP) == RoleMap(user=None)
    assert RoleMap.parse("admin=,user=") == RoleMap(admin=None)
    with pytest.raises(ValueError, match="XOMTRA_HA_ROLE_MAP"):
        RoleMap.parse("system-admin=xomtra.Admin")
    # ADR 126 (RM-043 PR 2): other roles only from the page Users, the map is a start error.
    for wrong in (
        "admin=xomtra.Admin,user=xomtra.Reader",
        "admin=xomtra.Reader,user=",
        "admin=xomtra.Admin,user=xomtra.Admin",
    ):
        with pytest.raises(ValueError, match="XOMTRA_HA_ROLE_MAP"):
            RoleMap.parse(wrong)


def test_roles_for() -> None:
    admin, plain = HAUser.from_reply(ADMIN_USER), HAUser.from_reply(PLAIN_USER)
    owner = HAUser("u0", "Owner", is_owner=True, is_admin=False)
    assert roles_for(admin, RoleMap()) == ["xomtra.Admin"]
    assert roles_for(owner, RoleMap()) == ["xomtra.Admin"]
    assert roles_for(plain, RoleMap()) == []  # by default only administrators
    readers = RoleMap(user="xomtra.Reader")
    assert roles_for(plain, readers) == ["xomtra.Reader"]
    assert roles_for(plain, readers, ["jana", "u9"]) == []
    # By id only: names in Home Assistant are not unique (ADR 098 N7).
    assert roles_for(admin, readers, ["JANA", "jana"]) == []
    assert roles_for(admin, readers, [admin.id]) == ["xomtra.Admin"]
    assert roles_for(plain, readers, ["u2"]) == ["xomtra.Reader"]


# ---- configuration -------------------------------------------------------------------


def test_ha_auth_settings() -> None:
    with pytest.raises(ValidationError, match=r"Home Assistant auth requires: .*XOMTRA_HA_URL"):
        Settings(
            auth_mode="ha",
            access_mode="public",
            base_url=BASE,  # type: ignore[arg-type]
            jwt_signing_key=SecretStr("k" * 40),
            **AUDIT,
        )
    s = Settings(
        auth_mode="ha",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.lan:8123",
        jwt_signing_key=SecretStr("k" * 40),
        ha_allowed_users="u1, Petr",  # type: ignore[arg-type]
        **AUDIT,
    )
    assert s.browser_ha_url == "http://ha.lan:8123"
    assert s.ha_allowed_users == ["u1", "Petr"]
    with pytest.raises(ValidationError, match="XOMTRA_HA_ROLE_MAP"):
        Settings(auth_mode="ha", access_mode="public", ha_role_map="x=y", **AUDIT)  # type: ignore[arg-type]


def test_local_access_needs_only_the_audit_database() -> None:
    with pytest.raises(ValidationError, match="Local access requires"):
        Settings(access_mode="local")
    s = Settings(access_mode="local", **AUDIT)  # type: ignore[arg-type]
    assert isinstance(build_auth(s), PersonalTokenVerifier)


def test_build_auth_ha() -> None:
    s = Settings(
        auth_mode="ha",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.lan:8123",
        ha_auth_url="https://ha.example.org",
        jwt_signing_key=SecretStr("k" * 40),
        **AUDIT,
    )
    auth = build_auth(s)
    assert isinstance(auth, HomeAssistantProvider)
    assert auth._upstream_authorization_endpoint == "https://ha.example.org/auth/authorize"
    assert auth._upstream_token_endpoint == "http://ha.lan:8123/auth/token"
    assert auth._upstream_client_id == f"{BASE}/"
    assert auth._upstream_client_secret is None
    # ADR 126 O16 (PR 4a-3): personal tokens on /mcp from the same audit database.
    assert isinstance(auth._tokens, PersonalTokenVerifier)


# ---- Home Assistant token verifier ---------------------------------------------------


async def test_ha_verifier(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = ADMIN_USER
    verifier = HomeAssistantTokenVerifier(ha_url=url, role_map=RoleMap())
    token = await verifier.verify_token(VALID_TOKEN)
    assert token is not None
    assert token.claims["roles"] == ["xomtra.Admin"]
    ident = identity_from_claims(token.claims, token.scopes)
    assert (ident.subject, ident.username, ident.idp) == ("u1", "Jana", "ha")
    assert await verifier.verify_token("wrong") is None
    # Cached: a second check does not ask HA again.
    calls = len(fake.received)
    assert await verifier.verify_token(VALID_TOKEN) is not None
    assert len(fake.received) == calls


async def test_ha_verifier_refuses_users_without_role(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = PLAIN_USER
    verifier = HomeAssistantTokenVerifier(ha_url=url, role_map=RoleMap(user=None))
    assert await verifier.verify_token(VALID_TOKEN) is None


async def test_ha_verifier_unreachable_is_not_a_verdict() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    verifier = HomeAssistantTokenVerifier(ha_url=f"http://127.0.0.1:{port}", role_map=RoleMap())
    with pytest.raises(TokenVerificationError):
        await verifier.verify_token("any")


async def test_provider_refuses_not_allowed_user_at_token_exchange(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = PLAIN_USER
    provider = HomeAssistantProvider(
        base_url=BASE,
        ha_url=url,
        ha_auth_url=url,
        jwt_signing_key="k" * 40,
        role_map=RoleMap(),
        allowed_users=["u1"],
        require_mfa=False,
    )
    with pytest.raises(TokenError):
        await provider._extract_upstream_claims({"access_token": VALID_TOKEN})
    fake.results["auth/current_user"] = ADMIN_USER
    claims = await provider._extract_upstream_claims({"access_token": VALID_TOKEN})
    assert claims is not None
    assert claims["idp"] == "ha"


# ---- personal tokens -----------------------------------------------------------------


def test_memory_store_lifecycle() -> None:
    store = MemoryTokenStore()
    info, token = store.issue(
        owner="jana",
        description="laptop",
        role="xomtra.Reader",
        created_by="admin",
        expires_at=expiry(30),
    )
    assert token.startswith(f"xmt_{info.id}_")
    assert len(token) > 50
    found = store.verify(token_hash(token))
    assert found is not None
    assert found.last_used_at is not None
    assert store.verify(token_hash(token + "x")) is None
    assert store.revoke(info.id, "admin") is True
    assert store.revoke(info.id, "admin") is False
    assert store.verify(token_hash(token)) is None
    _, old = store.issue(
        owner="x",
        description="y",
        role="xomtra.Reader",
        created_by=None,
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    assert store.verify(token_hash(old)) is None
    assert expiry(0) is None


async def test_personal_token_verifier() -> None:
    store = MemoryTokenStore()
    info, token = store.issue(
        owner="jana",
        description="laptop",
        role="xomtra.Reader",
        created_by=None,
        expires_at=None,
    )
    verifier = PersonalTokenVerifier(store, cache_seconds=0)
    access = await verifier.verify_token(token)
    assert access is not None
    ident = identity_from_claims(access.claims, access.scopes)
    assert ident.subject == f"token:{info.id}"
    assert ident.username == "jana"
    assert ident.roles == ("xomtra.Reader",)
    assert ident.idp == "token"
    assert await verifier.verify_token("not-a-token") is None
    store.revoke(info.id, None)
    assert await verifier.verify_token(token) is None


async def test_token_has_the_role_of_its_user() -> None:
    """ADR 097 B: like a long-lived token of HA, at most the token's cap; tokens from
    before keep their fixed role."""
    access = MemoryAccessStore()
    access.ha_user_seen("u1", "Jana", True)
    access.ha_user_seen("u2", "Petr", False)
    access.set_ha_user_role("u2", "xomtra.Reader", "Jana")
    store = MemoryTokenStore(role_of=access.principal_role)
    verifier = PersonalTokenVerifier(store, cache_seconds=0)

    def issue(role: str, user: str | None) -> str:
        return store.issue(
            owner="x",
            description="d",
            role=role,
            created_by=None,
            expires_at=None,
            user_principal=user,
        )[1]

    async def roles(token: str) -> tuple[str, ...]:
        found = await verifier.verify_token(token)
        assert found is not None
        return identity_from_claims(found.claims, found.scopes).roles

    jana_full, jana_reader = issue("xomtra.Admin", "ha:u1"), issue("xomtra.Reader", "ha:u1")
    petr, old = issue("xomtra.Admin", "ha:u2"), issue("xomtra.Admin", None)
    assert await roles(jana_full) == ("xomtra.Admin",)
    assert await roles(jana_reader) == ("xomtra.Reader",)
    assert await roles(petr) == ("xomtra.Reader",)  # never more than the user
    assert await roles(old) == ("xomtra.Admin",)  # fixed, from before
    access.set_ha_user_role("u2", None, "Jana")
    assert await roles(petr) == ()  # no role: whoami only
    access.ha_directory_sync([DirectoryEntry("u1", True, False)])  # Jana no HA admin
    assert await roles(jana_full) == ()
    assert await roles(petr) == ()  # u2 not listed any more: inactive


async def test_directory_deadlines_of_tokens_and_sessions() -> None:
    """ADR 126 O13: HA's user directory older than 7 days makes an Admin a Reader, older
    than 30 days leaves other HA users without a role; Entra users have no deadline."""
    access = ConfirmingAccessStore()
    access.ha_user_seen("a", "Adam", True)
    access.ha_user_seen("r", "Rita", False)
    access.set_ha_user_role("r", "xomtra.Reader", "Adam")
    access.entra_user_seen("entra:t:e", "Eva", "e", None)
    give_role(access, "entra:t:e", "xomtra.Admin", "test")  # ADR 126 A2: no seeding
    store = MemoryTokenStore(role_of=access.owner_role)
    adam = store.issue(
        owner="a",
        description="d",
        role="xomtra.Admin",
        created_by=None,
        expires_at=None,
        user_principal="ha:a",
    )[1]

    def role_of_token() -> str | None:
        info = store.verify(hashlib.sha256(adam.encode()).digest())
        assert info is not None
        return info.effective_role

    access.session_touch("s-a", "ha", "a", "Adam", 180)
    access.session_touch("s-r", "ha", "r", "Rita", 180)

    def roles() -> tuple[str | None, ...]:
        a, r = access.session_check("s-a"), access.session_check("s-r")
        assert a is not None
        assert r is not None
        return a.effective_role, r.effective_role, role_of_token(), access.owner_role("entra:t:e")

    assert roles() == ("xomtra.Admin", "xomtra.Reader", "xomtra.Admin", "xomtra.Admin")
    access.directory_listed_at = datetime.now(UTC) - timedelta(days=7, seconds=1)
    assert roles() == ("xomtra.Reader", "xomtra.Reader", "xomtra.Reader", "xomtra.Admin")
    access.directory_listed_at = datetime.now(UTC) - timedelta(days=30, seconds=1)
    assert roles() == (None, None, None, "xomtra.Admin")
    access.ha_directory_deadlines(False)  # the add-on (Ingress): no deadlines
    assert roles() == ("xomtra.Admin", "xomtra.Reader", "xomtra.Admin", "xomtra.Admin")
    access.ha_directory_deadlines(True)
    access.ha_directory_sync([DirectoryEntry("a", True, True), DirectoryEntry("r", True, False)])
    assert roles() == ("xomtra.Admin", "xomtra.Reader", "xomtra.Admin", "xomtra.Admin")
    old = access.directory_listed_at = datetime.now(UTC) - timedelta(days=8)
    access.ha_directory_sync([])  # an empty listing records nothing
    assert access.directory_listed_at == old


def test_identity_of_entra_and_others() -> None:
    entra = identity_from_claims({"tid": "t1", "oid": "o1", "roles": ["xomtra.Admin"]}, [])
    assert (entra.idp, entra.principal) == ("entra", "entra:t1:o1")
    ha = identity_from_claims({"sub": "u1", "idp": "ha"}, [])
    assert ha.principal == "ha:u1"
    # No silent default any more (ADR 098 N6).
    assert identity_from_claims({"sub": "x"}, []).idp is None
    assert identity_from_claims({"sub": "x"}, []).principal is None


async def test_entra_users_get_their_role_from_xomtra() -> None:
    """ADR 097 B1: the app role is taken over once, at the first sign-in to the admin GUI;
    then xomtra's database decides. The connector itself never takes it over."""
    from xomtra_mcp.access import EntraRoles

    access = MemoryAccessStore()
    roles = EntraRoles(access, ttl=0)
    first = identity_from_claims({"tid": "t", "oid": "a", "roles": ["xomtra.Admin"]}, [])
    other = identity_from_claims({"tid": "t", "oid": "b", "roles": []}, [])
    assert await roles(first) == ()  # first seen by the connector: waits for a role
    assert access.entra["entra:t:a"].role is None
    # ADR 126 A2: the sign-in to the admin GUI takes no app role over either.
    access.entra_user_seen("entra:t:a", "A", "a", "xomtra.Admin")
    assert await roles(first) == ()
    give_role(access, "entra:t:a", "xomtra.Admin", "setup link")
    assert await roles(first) == ("xomtra.Admin",)
    assert await roles(other) == ()  # waits for a role
    give_role(access, "entra:t:b", "xomtra.Admin", "admin")
    give_role(access, "entra:t:a", "xomtra.Reader", "admin")
    assert await roles(first) == ("xomtra.Reader",)  # the app role does not count
    with pytest.raises(LastAdminError):  # the last active admin keeps the role
        give_role(access, "entra:t:b", "xomtra.Reader", "admin")
    assert await roles(other) == ("xomtra.Admin",)
    # Review of #268: an unknown role, and a caller who is no admin, change nothing.
    with pytest.raises(RoleChangeRefused):
        access.set_entra_user_role("entra:t:a", "x.Energy", "admin", "entra:t:b")
    with pytest.raises(RoleChangeRefused):
        access.set_entra_user_role("entra:t:a", None, "a", "entra:t:a")
    # A missing caller is refused; the setup link may only make an admin.
    for by, role in ((None, None), (None, "xomtra.Admin"), (SETUP_CODE, "xomtra.Reader")):
        with pytest.raises(RoleChangeRefused):
            access.set_entra_user_role("entra:t:a", role, "x", by)
    assert access.set_entra_user_role("entra:t:a", None, "b", "entra:t:b") is True

    class Down(MemoryAccessStore):
        def entra_user_seen_connector(self, *args: Any) -> str | None:
            raise AccessStoreError("down")

    assert await EntraRoles(Down())(first) == ()  # fail closed


async def test_policy_takes_entra_roles_from_xomtra() -> None:
    from xomtra_mcp.access import EntraRoles
    from xomtra_mcp.guard import PolicyMiddleware
    from xomtra_mcp.policy import Policy

    access = MemoryAccessStore()
    ident = identity_from_claims({"tid": "t", "oid": "a", "roles": ["xomtra.Admin"]}, [])
    access.entra_user_seen("entra:t:a", "A", "a", None)  # admin GUI sign-in
    give_role(access, "entra:t:a", "xomtra.Admin", "test")  # ADR 126 A2: no seeding
    guard = PolicyMiddleware(
        Policy.load(None),
        MemoryAuditSink(),
        lambda: ident,
        CachedReaderFilter(dict),
        EntraRoles(access, ttl=0),
    )
    who, allowed = await guard._access()
    assert who.roles == ("xomtra.Admin",)
    assert allowed.can_call("ha_overview")
    access.entra_user_seen("entra:t:b", "B", "b", None)
    give_role(access, "entra:t:b", "xomtra.Admin", "test")  # not the last admin
    give_role(access, "entra:t:a", None, "admin")
    who, allowed = await guard._access()
    assert who.roles == ()
    assert not allowed.can_call("ha_overview")
    assert allowed.can_call("whoami")
    # Without the database (no source of roles) an Entra caller gets no role.
    who, _ = await PolicyMiddleware(Policy.load(None), MemoryAuditSink(), lambda: ident)._access()
    assert who.roles == ()


async def test_personal_token_verifier_store_down() -> None:
    class Down(MemoryTokenStore):
        def verify(self, digest: bytes, client_ip: str | None = None) -> Any:
            raise TokenStoreError("down")

    with pytest.raises(TokenVerificationError):
        await PersonalTokenVerifier(Down()).verify_token("xmt_x_y")


# ---- local MCP endpoint over HTTP ----------------------------------------------------


def local_server(store: MemoryTokenStore, audit: MemoryAuditSink) -> Any:
    settings = Settings(access_mode="local", **AUDIT)  # type: ignore[arg-type]
    # No database here: the Reader's settings come from an empty store (defaults).
    return create_server(
        settings, tokens=store, audit=audit, reader_filter=CachedReaderFilter(dict)
    )


INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


@asynccontextmanager
async def http_client(server: Any) -> AsyncIterator[httpx2.AsyncClient]:
    app = server.http_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        yield client


async def test_local_endpoint_requires_a_valid_token() -> None:
    store, audit = MemoryTokenStore(), MemoryAuditSink()
    info, token = store.issue(
        owner="jana",
        description="laptop",
        role="xomtra.Reader",
        created_by=None,
        expires_at=None,
    )
    async with http_client(local_server(store, audit)) as client:
        assert (await client.post("/mcp", json=INIT, headers=HEADERS)).status_code == 401
        bad = HEADERS | {"authorization": "Bearer xmt_nope_nope"}
        assert (await client.post("/mcp", json=INIT, headers=bad)).status_code == 401
        ok = await client.post(
            "/mcp", json=INIT, headers=HEADERS | {"authorization": f"Bearer {token}"}
        )
        assert ok.status_code == 200
    assert store.verify(token_hash(token)) is not None
    assert info.id


# ---- Claude Desktop extension --------------------------------------------------------


def test_mcpb_contents() -> None:
    data = desktop.build_mcpb("https://xomtra.lan/mcp", version="1.2.3")
    assert data == desktop.build_mcpb("https://xomtra.lan/mcp", version="1.2.3")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert sorted(archive.namelist()) == ["icon.png", "manifest.json", "server/index.js"]
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["version"] == "1.2.3"
    assert manifest["user_config"]["url"]["default"] == "https://xomtra.lan/mcp"
    assert manifest["user_config"]["token"]["sensitive"] is True
    assert manifest["server"]["mcp_config"]["env"]["XOMTRA_TOKEN"] == "${user_config.token}"
    assert "xmt_" not in json.dumps(manifest["user_config"]["url"])
    assert manifest["user_config"]["allow_http"]["default"] is False


PEM = b"-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"


def test_mcpb_carries_the_local_ca() -> None:
    data = desktop.build_mcpb("https://xomtra.lan/mcp", version="1.2.3", ca_pem=PEM)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.read(desktop.CA_NAME) == PEM
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["user_config"]["ca_file"]["description"] == desktop.BUNDLED_CA_NOTE
    # Never the token: only the address and the (public) certificate are personalized.
    assert "xmt_" not in data.decode("latin-1")


@pytest.mark.parametrize(
    "data",
    [b"", b"hello", PEM + PEM, b"-----BEGIN PRIVATE KEY-----\nx\n-----END CERTIFICATE-----"],
)
def test_mcpb_refuses_anything_but_one_certificate(data: bytes) -> None:
    assert not desktop.is_ca_pem(data)
    with pytest.raises(ValueError, match="PEM"):
        desktop.build_mcpb("https://xomtra.lan/mcp", ca_pem=data)


def test_mcpb_for_an_http_endpoint_allows_http() -> None:
    """The add-on serves MCP on plain http in the LAN; its download must work as is."""
    plain = desktop.manifest("http://homeassistant.local:8000/mcp")
    assert plain["user_config"]["allow_http"]["default"] is True
    assert desktop.manifest()["user_config"]["allow_http"]["default"] is False


@pytest.fixture
def running_local_server() -> Iterator[tuple[str, str, MemoryTokenStore]]:
    store, audit = MemoryTokenStore(), MemoryAuditSink()
    _, token = store.issue(
        owner="jana",
        description="desktop",
        role="xomtra.Reader",
        created_by=None,
        expires_at=None,
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = local_server(store, audit).http_app()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}/mcp", token, store
    finally:
        server.should_exit = True
        thread.join(5)


def run_bridge(
    url: str,
    token: str,
    lines: list[dict[str, Any]],
    wait_for: int,
    env: dict[str, str] | None = None,
    *,
    required: bool = False,
    script: Path | None = None,
) -> list[Any]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = script or Path(desktop.__file__).parent / "server" / "index.js"
    # required: loaded by another module, as Claude Desktop's built-in Node does.
    args = [node, "-e", f"require({json.dumps(str(script))})"] if required else [node, str(script)]
    proc = subprocess.Popen(  # noqa: S603 - test runs our own script
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={"XOMTRA_URL": url, "XOMTRA_TOKEN": token, "PATH": "", **(env or {})},
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    out: list[Any] = []
    for line in lines:
        proc.stdin.write(json.dumps(line) + "\n")
        proc.stdin.flush()
    while len(out) < wait_for:
        raw = proc.stdout.readline()
        if not raw:
            break
        out.append(json.loads(raw))
    proc.stdin.close()
    proc.wait(10)
    return out


def test_desktop_bridge_end_to_end(running_local_server: tuple[str, str, Any]) -> None:
    url, token, _ = running_local_server
    replies = run_bridge(
        url,
        token,
        [
            INIT,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "whoami", "arguments": {}},
            },
        ],
        wait_for=3,
    )
    by_id = {r["id"]: r for r in replies}
    assert by_id[1]["result"]["serverInfo"]["name"] == "xomtra"
    names = {t["name"] for t in by_id[2]["result"]["tools"]}
    assert {"whoami", "server_info"} <= names
    who = by_id[3]["result"]["structuredContent"]
    assert who["username"] == "jana"
    assert who["identity_provider"] == "token"


def test_desktop_bridge_starts_when_another_module_loads_it(
    running_local_server: tuple[str, str, Any],
) -> None:
    """Claude Desktop's built-in Node loads the script from its own loader, where
    require.main is not the script; the bridge must answer there too."""
    url, token, _ = running_local_server
    replies = run_bridge(url, token, [INIT], wait_for=1, required=True)
    assert replies[0]["result"]["serverInfo"]["name"] == "xomtra"


def test_desktop_bridge_reports_a_refused_token(
    running_local_server: tuple[str, str, Any],
) -> None:
    url, _, _ = running_local_server
    replies = run_bridge(url, "xmt_wrong_token", [INIT], wait_for=1)
    assert "refused the token" in replies[0]["error"]["message"]


def test_desktop_bridge_reports_an_unreachable_server_quickly() -> None:
    """Claude Desktop waits 60 s for an answer; a connection that does not open (macOS
    Local Network permission, wrong address) gets an error with a hint well before."""
    started = time.monotonic()
    replies = run_bridge(
        "http://10.255.255.1:8000/mcp",  # not routed: the connection never opens
        "xmt_x",
        [INIT],
        wait_for=1,
        env={"XOMTRA_ALLOW_HTTP": "true", "XOMTRA_CONNECT_TIMEOUT_MS": "500"},
    )
    assert time.monotonic() - started < 20
    message = replies[0]["error"]["message"]
    assert message.startswith("Cannot reach xomtra at http://10.255.255.1:8000")
    assert "Local Network" in message


def test_desktop_bridge_refuses_plain_http_to_lan() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = Path(desktop.__file__).parent / "server" / "index.js"
    proc = subprocess.run(  # noqa: S603
        [node, str(script)],
        input="",
        capture_output=True,
        text=True,
        env={"XOMTRA_URL": "http://192.168.1.5/mcp", "XOMTRA_TOKEN": "xmt_x", "PATH": ""},
        timeout=10,
        check=False,
    )
    assert proc.returncode == 1
    assert "unencrypted" in proc.stderr


# ---- access list, two-factor authentication and sessions (ADR 081) ---------------------

MFA = {"mfa_modules": [{"id": "totp", "name": "Authenticator app", "enabled": True}]}


def test_ha_user_mfa_and_listed_role() -> None:
    plain = HAUser.from_reply(PLAIN_USER)
    assert plain.mfa is False
    assert HAUser.from_reply({**PLAIN_USER, **MFA}).mfa is True
    off = {"mfa_modules": [{"id": "totp", "enabled": False}]}
    assert HAUser.from_reply({**PLAIN_USER, **off}).mfa is False
    assert HAUser.from_reply({**PLAIN_USER, "mfa_modules": []}).mfa is False
    # Only a real boolean true counts (fail-closed, N193-1).
    for odd in ("false", "true", 1, [1]):
        reply = {**PLAIN_USER, "mfa_modules": [{"id": "totp", "enabled": odd}]}
        assert HAUser.from_reply(reply).mfa is False
    # Default role map (ADR 081): other HA users need a role from the access list.
    default = RoleMap.parse(ha_auth.DEFAULT_ROLE_MAP)
    assert roles_for(plain, default) == []
    assert roles_for(plain, default, listed="xomtra.Reader") == ["xomtra.Reader"]
    assert roles_for(HAUser.from_reply(ADMIN_USER), default) == ["xomtra.Admin"]


def test_session_id_reads_the_issuer() -> None:
    import base64

    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    token = f"{part({'alg': 'HS256'})}.{part({'iss': 'rt-1', 'exp': 1})}.sig"
    assert session_id(token) == "rt-1"
    assert session_id("not-a-jwt") is None
    assert session_id("a.!!!.c") is None
    assert session_id(f"{part({})}.{part({'iss': 5})}.sig") is None


async def test_verifier_access_list_and_mfa(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    store = MemoryAccessStore()
    verifier = HomeAssistantTokenVerifier(
        pairing_key=b"k" * 32,
        ha_url=url,
        role_map=RoleMap.parse(ha_auth.DEFAULT_ROLE_MAP),
        store=store,
        require_mfa=True,
        cache_seconds=0,
    )
    fake.results["auth/current_user"] = {**PLAIN_USER, **MFA}
    with pytest.raises(ha_auth.RefusedError, match="no access to xomtra yet"):
        await verifier.checked_claims(VALID_TOKEN)
    # The attempt is recorded so the admin sees who is waiting.
    assert [u.ha_user_id for u in store.ha_users()] == ["u2"]
    assert store.set_ha_user_role("u2", "xomtra.Reader", "admin")
    claims = await verifier.checked_claims(VALID_TOKEN)
    assert claims["roles"] == ["xomtra.Reader"]
    # Without two-factor authentication: refused, also for administrators.
    fake.results["auth/current_user"] = ADMIN_USER
    with pytest.raises(ha_auth.RefusedError, match="two-factor") as refused:
        await verifier.checked_claims(VALID_TOKEN)
    assert "XOMTRA_HA_REQUIRE_MFA=false" in str(refused.value)  # both ways out (ADR 115)
    assert await verifier.verify_token(VALID_TOKEN) is None


async def test_verifier_sessions_end_and_disconnect(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {**ADMIN_USER, **MFA}
    fake.results["auth/delete_refresh_token"] = None
    monkeypatch.setattr(ha_auth, "session_id", lambda _token: "rt-1")
    store = ConfirmingAccessStore()
    verifier = HomeAssistantTokenVerifier(
        pairing_key=b"k" * 32,
        ha_url=url,
        role_map=RoleMap(),
        store=store,
        require_mfa=True,
        session_days=180,
        cache_seconds=0,
    )
    # HA's user directory lists the user (an admin token of HA): XOMTRA_SESSION_DAYS.
    store.ha_user_seen("u1", "Jana", True)
    store.ha_directory_sync([DirectoryEntry("u1", True, True)])
    claims = await verifier.checked_claims(VALID_TOKEN)
    assert claims["sid"] == "rt-1"
    ends = datetime.fromisoformat(claims["session_expires_at"])
    assert timedelta(days=179) < ends - datetime.now(UTC) <= timedelta(days=180)
    assert identity_from_claims(claims, []).session_expires_at == claims["session_expires_at"]
    (row,) = store.sessions()
    assert (row.idp, row.subject, row.name) == ("ha", "u1", "Jana")
    # Disconnected in the admin GUI: refused, and the HA session is deleted.
    assert store.revoke_session("rt-1", "admin")
    with pytest.raises(ha_auth.RefusedError, match="has ended"):
        await verifier.checked_claims(VALID_TOKEN)
    deleted = [m for m in fake.received if m.get("type") == "auth/delete_refresh_token"]
    assert deleted
    assert deleted[-1]["refresh_token_id"] == "rt-1"
    # Expired: refused too.
    store.rows["rt-1"].revoked_at = None
    store.rows["rt-1"].expires_at = datetime.now(UTC) - timedelta(seconds=1)
    with pytest.raises(ha_auth.RefusedError, match="has ended"):
        await verifier.checked_claims(VALID_TOKEN)


def test_session_ends_without_the_directory() -> None:
    """ADR 098 O1: without HA's user directory a sign-in ends 30 days after it started."""
    now = datetime(2026, 12, 1, tzinfo=UTC)
    start = now - timedelta(days=40)
    full = start + timedelta(days=180)
    assert session_ends("ha", start, full, None, now) == start + timedelta(days=30)
    assert session_ends("ha", start, full, now - timedelta(minutes=5), now) == full
    # A directory last listed more than a day ago no longer counts.
    stale = now - DIRECTORY_FRESH - timedelta(seconds=1)
    assert session_ends("ha", start, full, stale, now) == start + timedelta(days=30)
    assert session_ends("ha", start, full, now - DIRECTORY_FRESH, now) == full
    # A shorter XOMTRA_SESSION_DAYS stays; other identity providers are not HA users.
    short = start + timedelta(days=7)
    assert session_ends("ha", start, short, None, now) == short
    assert session_ends("entra", start, full, None, now) == full
    assert NO_DIRECTORY_SESSION_DAYS == 30


async def test_verifier_session_without_the_directory(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 098 O1: a removed HA user keeps no connector past 30 days without the directory;
    the end follows the directory as it appears or goes away."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = {**ADMIN_USER, **MFA}
    fake.results["auth/delete_refresh_token"] = None
    monkeypatch.setattr(ha_auth, "session_id", lambda _token: "rt-1")
    store = ConfirmingAccessStore()
    audit = MemoryAuditSink()
    verifier = HomeAssistantTokenVerifier(
        pairing_key=b"k" * 32,
        ha_url=url,
        role_map=RoleMap(),
        store=store,
        require_mfa=True,
        session_days=180,
        cache_seconds=0,
        audit=audit,
    )
    claims = await verifier.checked_claims(VALID_TOKEN)
    ends = datetime.fromisoformat(claims["session_expires_at"])
    assert timedelta(days=29) < ends - datetime.now(UTC) <= timedelta(days=30)
    (row,) = store.sessions()
    assert row.expires_at == ends
    # 31 days later: refused, with or without the HA token (checked against the session).
    store.rows["rt-1"].created_at -= timedelta(days=31)
    with pytest.raises(ha_auth.RefusedError, match="has ended"):
        await verifier.checked_claims(VALID_TOKEN)
    assert await verifier.verify_token(VALID_TOKEN) is None
    (refused,) = [r for r in audit.records if r.tool == "connector:session_refused"]
    assert refused.arguments == {"session": "rt-1"}
    assert refused.error is not None
    assert "has ended" in refused.error
    assert not store.sessions()[0].active()
    # The admin adds an admin token of HA: the directory lists the user, 180 days apply.
    store.ha_directory_sync([DirectoryEntry("u1", True, True)])
    state = store.session_check("rt-1")
    assert state is not None
    assert state.session.active()
    assert (await verifier.session_claims(state))["sid"] == "rt-1"
    # The directory stops (token without admin rights again): after a day, 30 days apply.
    store.users["u1"].directory_at = datetime.now(UTC) - timedelta(days=2)
    state = store.session_check("rt-1")
    assert state is not None
    assert not state.session.active()
    with pytest.raises(ha_auth.RefusedError, match="has ended"):
        await verifier.session_claims(state)


async def test_connector_claims_follow_the_effective_role() -> None:
    """ADR 126 C: the connector's role is the session's effective role, not the user's
    stored role; no effective role is a refusal."""
    store = ConfirmingAccessStore()
    store.ha_user_seen("a", "Adam", True)
    store.ha_user_seen("r", "Rita", False)
    store.set_ha_user_role("r", "xomtra.Reader", "Adam")
    verifier = HomeAssistantTokenVerifier(
        pairing_key=b"k" * 32,
        ha_url="http://ha.invalid",
        role_map=RoleMap.parse(ha_auth.DEFAULT_ROLE_MAP),
        store=store,
        cache_seconds=0,
    )
    store.session_touch("s-a", "ha", "a", "Adam", 180)
    store.session_touch("s-r", "ha", "r", "Rita", 180)

    async def roles(sid: str) -> list[str]:
        state = store.session_check(sid)
        assert state is not None
        return list((await verifier.session_claims(state))["roles"])

    assert await roles("s-a") == ["xomtra.Admin"]
    assert await roles("s-r") == ["xomtra.Reader"]
    # The effective role wins over the stored role of the user.
    state = store.session_check("s-a")
    assert state is not None
    assert (await verifier.session_claims(replace(state, effective_role="xomtra.Reader")))[
        "roles"
    ] == ["xomtra.Reader"]
    with pytest.raises(ha_auth.RefusedError, match="no access"):
        await verifier.session_claims(replace(state, effective_role=None))
    # An old directory: the admin acts as Reader, after 30 days other users are refused.
    store.directory_listed_at = datetime.now(UTC) - timedelta(days=8)
    assert await roles("s-a") == ["xomtra.Reader"]
    assert await roles("s-r") == ["xomtra.Reader"]
    store.directory_listed_at = datetime.now(UTC) - timedelta(days=31)
    for sid in ("s-a", "s-r"):
        with pytest.raises(ha_auth.RefusedError, match="no access"):
            await roles(sid)


def _platforms_through_the_store(admin: PostgresAccessStore) -> None:
    """ADR 126 O14 (RM-043 PR 3a): the allowed platforms through PostgresAccessStore match
    the memory store."""
    memory = MemoryAccessStore()
    assert [(p.host, p.enabled) for p in admin.platforms()] == [
        (p.host, p.enabled) for p in memory.platforms()
    ]
    for store in (admin, memory):
        assert store.set_platform("example.org", True, "adm") is True
        assert store.set_platform("*.example.org", True, "adm") is False
        assert store.remove_platform("loopback") == "fixed"
        assert store.remove_platform("example.org") == "ok"
        assert store.remove_platform("example.org") == "unknown"


CALLBACKS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://Claude.AI:443/x?y#z",
    "http://127.0.0.1:33418/callback",
    "http://[::1]/cb",
    "https://127.0.0.1/cb",
    "http://claude.ai/cb",
    "https://loopback/cb",
    "http://localhost:8080/cb",
    "https://[::1]/cb",
    "https://claude.ai@evil.example/cb",
    "https://evil.example\\@claude.ai/cb",
    "https:///claude.ai",
    "HTTPS://claude.ai/cb",
    "https://claude.ai:99999/cb",
    "https://claude.ai:0/cb",
    "https://claude.ai /cb",
    "https://xn--claude-xx.ai/cb",
    "https://claude.ai\n",
    "https://claude.ai/cb\n",
    "https://\u212aaggle.com/cb",
    "https://cl\u0430ude.ai/cb",
    "https://claude.ai%2f@evil.example/cb",
    "",
)


def _pending_in_memory(store: MemoryAccessStore, **kw: Any) -> SessionInfo:
    now = datetime.now(UTC)
    store.entra.setdefault("entra:t:o", EntraUser("entra:t:o", "O", None, "xomtra.Reader"))
    store.entra.setdefault("entra:t:b", EntraUser("entra:t:b", "B", None, "xomtra.Admin"))
    row = SessionInfo(
        "p1",
        "entra",
        "t:o",
        None,
        kw.pop("created_at", now),
        now + timedelta(days=1),
        state="pending",
        callback=kw.pop("callback", "https://claude.ai/cb"),
        pairing_hash=pairing_hash("p1", "123456"),
    )
    store.rows["p1"] = row
    return row


def test_a_session_without_role_or_state_grants_nothing() -> None:
    row = SessionInfo("s", "entra", "t:o", None, datetime.now(UTC), datetime.now(UTC))
    assert (row.role, row.state) == (None, "pending")


def test_the_memory_store_refuses_like_access_session_confirm() -> None:
    """ADR 126 C1, C3, C6, C8 without Postgres (review of #274)."""
    store = MemoryAccessStore()
    _pending_in_memory(store, created_at=datetime.now(UTC) - timedelta(minutes=61))
    assert store.confirm_session("p1", "123456", "xomtra.Reader", "u", "entra:t:o") == "expired"
    for callback in ("https://example.org/cb", "http://127.0.0.1:9/cb", "https://claude.ai\n"):
        _pending_in_memory(store, callback=callback)
        assert store.confirm_session("p1", "123456", "xomtra.Reader", "u", "entra:t:o") == (
            "platform"
        ), callback
    store.set_platform("loopback", True, "adm")
    _pending_in_memory(store, callback="http://127.0.0.1:9/cb")
    assert store.confirm_session("p1", "123456", "xomtra.Reader", "u", "entra:t:o") == "ok"
    row = _pending_in_memory(store)
    assert store.confirm_session("p1", "123456", "xomtra.Admin", "u", "entra:t:o") == (
        "not_allowed"
    )
    assert store.confirm_session("p1", "123456", "xomtra.Reader", "u", None) == "not_allowed"
    for code in ("654321", "12345", "1234567", "123456\n"):
        assert store.confirm_session("p1", code, "xomtra.Reader", "u", "entra:t:o") == (
            "wrong_code"
        )
    assert store.confirm_session("p1", "", "xomtra.Reader", "u", "entra:t:o") == "revoked"
    assert row.revoked_at is not None
    assert row.revoked_by == "pairing code"
    assert store.confirm_session("p1", "123456", "xomtra.Reader", "u", "entra:t:o") == "unknown"


def test_only_the_admin_gui_confirms_connectors() -> None:
    """Who calls confirm_session (review of #274): only the admin GUI action of RM-043
    PR 3b-2, which audits the confirmation."""
    root = Path(__file__).parents[3]
    callers = sorted(
        str(f.relative_to(root))
        for top in ("services", "packages", "testing")
        for f in (root / top).rglob("*.py")
        if "/tests/" not in str(f)
        and f != root / "services/mcp-server/src/xomtra_mcp/access.py"
        and any(c in f.read_text(encoding="utf-8") for c in ("confirm_session", "session_confirm("))
    )
    assert callers == ["services/mcp-server/src/xomtra_mcp/admin/app.py"]


def _confirmation_through_the_store(admin: PostgresAccessStore, su: Any) -> None:
    """ADR 126 E (RM-043 PR 3b): one platform per callback in SQL and in Python (M4 of
    the review of #272), and the confirmation gives the same answers in both stores.
    ``su``: a superuser connection to the audit database, closed here."""
    with closing(su):
        su.autocommit = True
        _confirm_in_both(admin, su)


def _confirm_in_both(admin: PostgresAccessStore, su: Any) -> None:
    for uri in CALLBACKS:
        (row,) = admin._run("SELECT access.callback_platform(%s)", (uri,))
        assert row[0] == callback_platform(uri), uri
    memory = MemoryAccessStore()
    now = datetime.now(UTC)
    for store in (admin, memory):
        if store is admin:
            with su.cursor() as cur:
                cur.execute(
                    "INSERT INTO access.entra_user (principal, role) VALUES "
                    "('entra:t:o', 'xomtra.Reader'), ('entra:t:boss', 'xomtra.Admin') "
                    "ON CONFLICT (principal) DO UPDATE SET role = excluded.role"
                )
                cur.execute(
                    "INSERT INTO access.session (id, idp, subject, expires_at, state, "
                    "callback, pairing_hash) VALUES ('p1', 'entra', 't:o', now() + "
                    "interval '1 day', 'pending', 'https://claude.ai/cb', %s)",
                    (pairing_hash("p1", "123456"),),
                )
        else:
            memory.entra["entra:t:o"] = EntraUser("entra:t:o", "O", None, "xomtra.Reader")
            memory.entra["entra:t:boss"] = EntraUser("entra:t:boss", "B", None, "xomtra.Admin")
            memory.rows["p1"] = SessionInfo(
                "p1",
                "entra",
                "t:o",
                None,
                now,
                now + timedelta(days=1),
                role=None,
                state="pending",
                callback="https://claude.ai/cb",
                pairing_hash=pairing_hash("p1", "123456"),
            )
        answers = [
            store.confirm_session("p1", "123456", "xomtra.Reader", "u", "entra:t:nobody"),
            store.confirm_session("p1", "123456", "xomtra.Admin", "u", "entra:t:o"),
            store.confirm_session("p1", "654321", "xomtra.Reader", "u", "entra:t:o"),
            store.confirm_session("p1", "123456", "x.Energy", "u", "entra:t:boss"),
            store.confirm_session("p1", "123456", "xomtra.Admin", "u", "entra:t:boss"),
            store.confirm_session("p1", "123456", "xomtra.Reader", "u", "entra:t:boss"),
            store.confirm_session("p1", "123456", "xomtra.Reader", "u", "entra:t:boss"),
        ]
        assert answers == [
            "not_allowed",
            "not_allowed",
            "wrong_code",
            "unknown_role",
            "not_allowed",
            "ok",
            "not_pending",
        ], store
        (listed,) = [r for r in store.sessions() if r.id == "p1"]
        assert (listed.state, listed.role, listed.platform, listed.confirmed_by) == (
            "confirmed",
            "xomtra.Reader",
            "claude.ai",
            "u",
        )


def _last_admin_through_the_store(admin: PostgresAccessStore) -> None:
    """ADR 126 A2 (review of #268): the SQL refusal of the last admin maps to
    LastAdminError through the store, and the role stays."""
    assert admin.entra_user_seen("entra:t:a", "A", "a", "xomtra.Admin") is None
    assert give_role(admin, "entra:t:a", "xomtra.Admin", "link") is True
    with pytest.raises(LastAdminError):
        give_role(admin, "entra:t:a", "xomtra.Reader", "adm")
    assert admin.principal_role("entra:t:a") == "xomtra.Admin"
    assert give_role(admin, "entra:t:nobody", "xomtra.Reader", "adm") is False
    # L1 and L2: refused in SQL, mapped to RoleChangeRefused.
    admin.entra_user_seen("entra:t:b", "B", "b", None)
    with pytest.raises(RoleChangeRefused, match="unknown_role"):
        give_role(admin, "entra:t:b", "x.Energy", "adm")
    with pytest.raises(RoleChangeRefused, match="not_admin"):
        admin.set_entra_user_role("entra:t:a", "xomtra.Admin", "adm", "entra:t:nobody")
    for by, role in ((None, "xomtra.Admin"), (SETUP_CODE, None)):
        with pytest.raises(RoleChangeRefused, match="not_admin"):
            admin.set_entra_user_role("entra:t:b", role, "adm", by)


def _sessions_by_owner(admin: PostgresAccessStore) -> None:
    """The own connectors by owner, not from the newest of all (N-047)."""
    assert [x.id for x in admin.sessions("ha:u1")] == ["rt-1"]
    assert [x.id for x in admin.sessions("entra:t:o")] == ["e-1"]
    for nobody in ("ha:", "ha:u2", "entra:t:x", "u1", "x:u1", ""):
        assert admin.sessions(nobody) == [], nobody


@pytest.mark.skipif(not os.environ.get("XOMTRA_TEST_PG_DSN"), reason="needs XOMTRA_TEST_PG_DSN")
def test_postgres_store_session_without_the_directory() -> None:
    """ADR 098 O1 against the migrated audit database, through PostgresAccessStore: the
    MCP server's role (touch, check) and the admin GUI's role (sessions) see the same end."""
    psycopg2 = pytest.importorskip("psycopg2")
    from hacore import migrations as mig

    dsn = os.environ["XOMTRA_TEST_PG_DSN"]
    suffix = uuid.uuid4().hex[:10]
    name = f"o1_{suffix}"
    roles = {
        "audit_user": f"o1_mcp_{suffix}",
        "audit_admin_user": f"o1_adm_{suffix}",
        "ops_user": f"o1_ops_{suffix}",
    }
    su = psycopg2.connect(dsn)
    su.autocommit = True
    with su.cursor() as cur:
        for role in roles.values():
            cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")

    def as_role(role: str) -> PostgresAccessStore:
        return PostgresAccessStore(
            psycopg2.extensions.make_dsn(dsn, dbname=name, options=f"-c role={role}")
        )

    try:
        with closing(psycopg2.connect(dsn, dbname=name)) as conn:
            mig.migrate(
                conn,
                mig.load("audit"),
                mig.Params({**roles, "audit_db": name}, {"audit_retention_days": 90}),
                lambda n: '"' + n.replace('"', '""') + '"',
                version="test",
            )
        mcp, admin = as_role(roles["audit_user"]), as_role(roles["audit_admin_user"])
        _last_admin_through_the_store(admin)
        _platforms_through_the_store(admin)
        mcp.ha_user_seen_connector("u1", "Jana", True)
        row = mcp.session_touch("rt-1", "ha", "u1", "Jana", 180)
        assert timedelta(days=29) < row.expires_at - datetime.now(UTC) <= timedelta(days=30)
        (listed,) = admin.sessions()
        assert listed.expires_at == row.expires_at
        # The MCP server's role does not list sessions (nor call the rule directly).
        with pytest.raises(AccessStoreError):
            mcp.sessions()
        # HA's user directory lists the user: 180 days for both roles.
        assert admin.ha_directory_sync([DirectoryEntry("u1", True, True)]) == 1
        state = mcp.session_check("rt-1")
        assert state is not None
        assert state.session.expires_at - state.session.created_at == timedelta(days=180)
        assert admin.sessions()[0].expires_at == state.session.expires_at
        # 40 days later, directory last listed two days ago: ended for both; Entra stays.
        with closing(psycopg2.connect(dsn, dbname=name)) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE access.session SET created_at = created_at - interval '40 days', "
                "expires_at = expires_at - interval '40 days'"
            )
            cur.execute("UPDATE access.ha_user SET directory_at = now() - interval '2 days'")
            cur.execute(
                "INSERT INTO access.session (id, idp, subject, created_at, expires_at) VALUES "
                "('e-1', 'entra', 't:o', now() - interval '40 days', now() + interval '140 days')"
            )
            conn.commit()
        state = mcp.session_check("rt-1")
        assert state is not None
        assert not state.session.active()
        by_id = {s.id: s for s in admin.sessions()}
        assert not by_id["rt-1"].active()
        assert by_id["e-1"].active()
        _sessions_by_owner(admin)
        _confirmation_through_the_store(admin, psycopg2.connect(dsn, dbname=name))
    finally:
        with su.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            for role in roles.values():
                cur.execute(f"DROP ROLE IF EXISTS {role}")
        su.close()


def test_provider_session_lifetime_and_settings() -> None:
    s = Settings(
        auth_mode="ha",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.lan:8123",
        jwt_signing_key=SecretStr("k" * 40),
        **AUDIT,
    )
    assert (s.session_days, s.ha_require_mfa) == (180, True)
    assert s.role_map == RoleMap(user=None)
    auth = build_auth(s, access=MemoryAccessStore())
    assert isinstance(auth, HomeAssistantProvider)
    assert auth._fallback_refresh_token_expiry_seconds == 180 * 86400
    assert auth._verifier.require_mfa is True
    with pytest.raises(ValidationError):
        Settings(auth_mode="ha", access_mode="public", session_days=400, **AUDIT)  # type: ignore[arg-type]
    # Entra values without the mode: a clear hint instead of a silent switch.
    with pytest.raises(ValidationError, match="XOMTRA_AUTH_MODE=entra"):
        Settings(
            access_mode="public",
            base_url=BASE,  # type: ignore[arg-type]
            entra_client_id="c",
            jwt_signing_key=SecretStr("k" * 40),
            **AUDIT,
        )


def test_expiry_warning() -> None:
    now = datetime(2026, 11, 27, tzinfo=UTC)
    assert expiry_warning(now + timedelta(days=20), now) is None
    text = expiry_warning(now + timedelta(days=10), now)
    assert text is not None
    assert "2026-12-07" in text


async def test_session_needs_no_ha_token_after_sign_in(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {**PLAIN_USER, **MFA}
    monkeypatch.setattr(ha_auth, "session_id", lambda _token: "rt-9")
    revoked: list[str] = []

    async def revoke(_url: str, token: str) -> bool:
        revoked.append(token)
        return True

    monkeypatch.setattr(ha_auth, "revoke_ha_refresh_token", revoke)
    store = ConfirmingAccessStore()
    store.ha_user_seen("u2", "Petr", False)
    store.set_ha_user_role("u2", "xomtra.Reader", "admin")
    provider = HomeAssistantProvider(
        base_url=BASE,
        ha_url=url,
        ha_auth_url=url,
        jwt_signing_key="k" * 40,
        role_map=RoleMap.parse(ha_auth.DEFAULT_ROLE_MAP),
        store=store,
        audit=(audit := MemoryAuditSink()),
    )
    # ADR 098: Claude's access tokens are short, its refresh token lasts the session.
    assert provider._fastmcp_access_token_expiry_seconds == 60 * 60
    assert provider._fallback_refresh_token_expiry_seconds == 180 * 86400
    assert provider._require_authorization_consent is True
    claims = await provider._extract_upstream_claims(
        {"access_token": VALID_TOKEN, "refresh_token": "ha-refresh"}
    )
    assert claims["roles"] == ["xomtra.Reader"]
    # The user's HA token is revoked right after the sign-in.
    assert revoked == ["ha-refresh"]
    verifier = provider._verifier
    verifier.cache_seconds = 0
    # Later requests: HA no longer accepts the token, the session carries on.
    fake.results["auth/current_user"] = None
    token = await verifier.verify_token("revoked-ha-token")
    assert token is not None
    assert token.claims["sid"] == "rt-9"
    # Removed from the access list: refused at once.
    store.set_ha_user_role("u2", None, "admin")
    assert await verifier.verify_token("revoked-ha-token") is None
    store.set_ha_user_role("u2", "xomtra.Reader", "admin")
    # Deactivated in HA (recorded by the admin GUI from HA's user directory): refused.
    store.ha_directory_sync([DirectoryEntry("u2", is_active=False, is_admin=False)])
    assert await verifier.verify_token("revoked-ha-token") is None
    store.ha_directory_sync([DirectoryEntry("u2", is_active=True, is_admin=True)])
    admin = await verifier.verify_token("revoked-ha-token")
    assert admin is not None
    assert admin.claims["roles"] == ["xomtra.Admin"]
    # Refused sign-in (a new sign-in has a new HA session): the HA token is revoked too.
    monkeypatch.setattr(ha_auth, "session_id", lambda _token: "rt-10")
    fake.results["auth/current_user"] = PLAIN_USER  # no two-factor authentication
    with pytest.raises(TokenError):
        await provider._extract_upstream_claims(
            {"access_token": VALID_TOKEN, "refresh_token": "ha-refresh-2"}
        )
    assert revoked == ["ha-refresh", "ha-refresh-2"]
    monkeypatch.setattr(ha_auth, "session_id", lambda _token: "rt-9")
    # Audit: sign-ins with the revocation of the HA token, refused sessions once per reason.
    signs = [r for r in audit.records if r.tool == "connector:sign_in"]
    assert [(r.decision, r.arguments["ha_token_revoked"]) for r in signs] == [
        ("allowed", True),
        ("denied", True),
    ]
    assert signs[0].arguments["session"] == "rt-9"
    assert signs[0].subject == "u2"
    store.revoke_session("rt-9", "admin")
    assert await verifier.verify_token("revoked-ha-token") is None
    assert await verifier.verify_token("revoked-ha-token") is None
    refused = [r.error for r in audit.records if r.tool == "connector:session_refused"]
    # Removed from the access list, deactivated in HA, disconnected: each once.
    assert len(refused) == 3
    assert "has ended" in str(refused[-1])


async def test_ha_user_directory(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["config/auth/list"] = [
        {"id": "u1", "name": "Jana", "is_owner": True, "is_active": True, "group_ids": []},
        {"id": "u2", "name": "Petr", "is_active": False, "group_ids": ["system-users"]},
        {"id": "u3", "name": "Eva", "is_active": True, "group_ids": ["system-admin"]},
    ]

    async def connection() -> tuple[str, str] | None:
        return url, VALID_TOKEN

    users = await ha_auth.HAUserDirectory(connection).users()
    assert users is not None
    assert users["u1"].is_admin
    assert not users["u2"].is_active
    assert users["u3"].is_admin

    async def nothing() -> tuple[str, str] | None:
        return None

    assert await ha_auth.HAUserDirectory(nothing).users() is None


@pytest.fixture
def tls_server(tmp_path: Path) -> Iterator[tuple[str, Path, Path]]:
    """HTTPS on 127.0.0.1 with a certificate of an own CA, like Caddy's local CA."""
    import ipaddress
    import ssl
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    def name(text: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])

    now = datetime.now(UTC)
    ca_key, leaf_key, other_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(3))
    ca = (
        x509.CertificateBuilder()
        .subject_name(name("test local CA"))
        .issuer_name(name("test local CA"))
        .public_key(ca_key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    leaf = (
        x509.CertificateBuilder()
        .subject_name(name("127.0.0.1"))
        .issuer_name(ca.subject)
        .public_key(leaf_key.public_key())
        .serial_number(2)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    other = (
        x509.CertificateBuilder()
        .subject_name(name("other CA"))
        .issuer_name(name("other CA"))
        .public_key(other_key.public_key())
        .serial_number(3)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(other_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    ca_file, other_file = tmp_path / "xomtra-ca.crt", tmp_path / "other-ca.crt"
    ca_file.write_bytes(ca.public_bytes(pem))
    other_file.write_bytes(other.public_bytes(pem))
    chain, key = tmp_path / "leaf.pem", tmp_path / "leaf.key"
    chain.write_bytes(leaf.public_bytes(pem))
    key.write_bytes(
        leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )

    class Refuse(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # the bridge only needs to get through TLS
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Refuse)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(chain, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{server.server_address[1]}/mcp", ca_file, other_file
    finally:
        server.shutdown()


def test_desktop_bridge_explains_an_untrusted_certificate(
    tls_server: tuple[str, Path, Path],
) -> None:
    url, ca_file, other_file = tls_server
    untrusted = run_bridge(url, "xmt_x", [INIT], wait_for=1)[0]["error"]["message"]
    assert "does not trust the certificate" in untrusted
    assert "/xomtra-ca.crt" in untrusted
    assert "Local Network" not in untrusted
    wrong = run_bridge(url, "xmt_x", [INIT], wait_for=1, env={"XOMTRA_CA_FILE": str(other_file)})
    assert "is not the one of this server" in wrong[0]["error"]["message"]
    # With the CA chosen in the extension settings, TLS succeeds (here: token refused).
    trusted = run_bridge(url, "xmt_x", [INIT], wait_for=1, env={"XOMTRA_CA_FILE": str(ca_file)})
    assert "refused the token" in trusted[0]["error"]["message"]


def _unpacked(tmp_path: Path, url: str, ca: Path) -> Path:
    data = desktop.build_mcpb(url, ca_pem=ca.read_bytes())
    target = tmp_path / "extension"
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(target)
    return target / "server" / "index.js"


def test_desktop_bridge_trusts_the_bundled_ca(
    tls_server: tuple[str, Path, Path], tmp_path: Path
) -> None:
    """The extension from the admin GUI trusts the server's CA without any setting."""
    url, ca_file, other_file = tls_server
    script = _unpacked(tmp_path / "good", url, ca_file)
    trusted = run_bridge(url, "xmt_x", [INIT], wait_for=1, script=script)
    assert "refused the token" in trusted[0]["error"]["message"]
    # A server with a new CA: download the extension again.
    stale = _unpacked(tmp_path / "stale", url, other_file)
    message = run_bridge(url, "xmt_x", [INIT], wait_for=1, script=stale)[0]["error"]["message"]
    assert "Download the extension again" in message
    # A CA chosen in the settings wins over the bundled one.
    chosen = run_bridge(
        url, "xmt_x", [INIT], wait_for=1, script=stale, env={"XOMTRA_CA_FILE": str(ca_file)}
    )
    assert "refused the token" in chosen[0]["error"]["message"]


async def test_refresh_is_checked_against_the_session(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 098: short access tokens; a refresh never goes to HA, the session decides."""
    from fastmcp.server.auth.oauth_proxy.upstream import OAuthError

    fake, url = fake_ha
    fake.results["auth/current_user"] = {**ADMIN_USER, **MFA}
    monkeypatch.setattr(ha_auth, "session_id", lambda _token: "rt-1")

    async def revoke(_url: str, _token: str) -> bool:
        return True

    monkeypatch.setattr(ha_auth, "revoke_ha_refresh_token", revoke)
    store = ConfirmingAccessStore()
    provider = HomeAssistantProvider(
        base_url=BASE,
        ha_url=url,
        ha_auth_url=url,
        jwt_signing_key="k" * 40,
        role_map=RoleMap.parse(ha_auth.DEFAULT_ROLE_MAP),
        store=store,
        access_token_minutes=15,
        audit=(audit := MemoryAuditSink()),
    )
    assert provider._fastmcp_access_token_expiry_seconds == 15 * 60
    signed = await provider._extract_upstream_claims(
        {"access_token": VALID_TOKEN, "refresh_token": "ha-refresh"}
    )
    assert signed["sid"] == "rt-1"
    # The upstream client "refreshes" without HA: it returns the stored token again.
    client = provider._create_upstream_oauth_client()
    with pytest.raises(OAuthError):
        await client.refresh_token(url, refresh_token="ha-refresh")
    reset = ha_auth._REFRESHING.set("stored-ha-access")
    try:
        reply = await client.refresh_token(url, refresh_token="ha-refresh")
    finally:
        ha_auth._REFRESHING.reset(reset)
    assert reply == {"access_token": "stored-ha-access", "token_type": "Bearer"}
    # The refreshed claims come from the session, HA is not asked (its token is revoked).
    fake.results["auth/current_user"] = None
    refreshed = await provider._extract_upstream_claims(reply)
    assert refreshed is not None
    assert refreshed["roles"] == ["xomtra.Admin"]
    assert [r.tool for r in audit.records] == ["connector:sign_in"]  # no second sign-in
    # Disconnected: the refresh fails, the connector asks to connect again.
    store.revoke_session("rt-1", "admin")
    with pytest.raises(TokenError):
        await provider._extract_upstream_claims(reply)
    assert audit.records[-1].tool == "connector:session_refused"
    # A refresh token FastMCP does not know has no stored HA token.
    assert await provider._stored_ha_access_token("not-a-token") is None


def test_entra_consent_stays_on() -> None:
    s = Settings(
        auth_mode="entra",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        entra_tenant_id="00000000-0000-0000-0000-000000000001",
        entra_client_id="00000000-0000-0000-0000-000000000002",
        entra_client_secret=SecretStr("secret"),
        jwt_signing_key=SecretStr("k" * 48),
        **AUDIT,  # type: ignore[arg-type]
    )
    auth = build_auth(s)
    assert auth._require_authorization_consent is True  # type: ignore[union-attr]
    assert auth._cimd_manager is None  # type: ignore[union-attr]  # ADR 126 E6 (review of #282)
    with pytest.raises(ValidationError):
        Settings(auth_mode="ha", access_mode="public", access_token_minutes=5, **AUDIT)  # type: ignore[arg-type]


def test_connector_sign_in_never_raises_the_admin_flag_or_reactivates() -> None:
    """The connector records a sign-in; HA's admin flag and the activity come from the
    admin GUI (its sign-in and HA's user directory)."""
    store = MemoryAccessStore()
    store.ha_user_seen_connector("a", "Adam", True)  # new: HA's flag of the sign-in
    assert store.principal_role("ha:a") == "xomtra.Admin"
    store.ha_user_seen("u1", "Rita", False)
    store.set_ha_user_role("u1", "xomtra.Reader", "admin")
    store.ha_directory_sync([DirectoryEntry("u1", False, False), DirectoryEntry("a", True, True)])
    assert store.ha_user_seen_connector("u1", "Rita", True) is None  # inactive: no role
    assert store.principal_role("ha:u1") is None
    assert not store.users["u1"].is_admin
    store.ha_user_seen_connector("a", "Adam", False)  # lowering is fine
    assert store.principal_role("ha:a") is None


async def test_an_entra_idp_claim_gives_no_role() -> None:
    """Review of #268 (N268-1): Entra sets its own "idp" claim for guests and personal
    accounts; tid and oid still make the caller an Entra user (roles from xomtra), and
    a named provider other than xomtra's own gets no role from its claims."""
    from xomtra_mcp.access import EntraRoles
    from xomtra_mcp.guard import PolicyMiddleware
    from xomtra_mcp.policy import Policy

    for idp in ("live.com", "https://sts.windows.net/t/"):
        ident = identity_from_claims(
            {"tid": "t", "oid": "a", "idp": idp, "roles": ["xomtra.Admin"]}, []
        )
        assert ident.idp == "entra"
        guard = PolicyMiddleware(
            Policy.load(None),
            MemoryAuditSink(),
            lambda ident=ident: ident,
            CachedReaderFilter(dict),
            EntraRoles(MemoryAccessStore(), ttl=0),
        )
        who, allowed = await guard._access()
        assert who.roles == ()
        assert not allowed.can_call("ha_overview")
    # A named stranger, no provider at all, and Entra's tid without oid: no role.
    for claims in (
        {"sub": "x", "idp": "github", "roles": ["xomtra.Admin"]},
        {"sub": "x", "roles": ["xomtra.Admin"]},
        {"sub": "x", "tid": "t", "roles": ["xomtra.Admin"]},
    ):
        stranger = identity_from_claims(claims, [])
        guard = PolicyMiddleware(
            Policy.load(None),
            MemoryAuditSink(),
            lambda stranger=stranger: stranger,
            CachedReaderFilter(dict),
        )
        who, allowed = await guard._access()
        assert who.roles == (), claims
        assert allowed.can_call("whoami")
        assert not allowed.can_call("ha_overview")
