"""Independent negative tests of RM-043 PR 2b (ADR 126 A2, O13; xomtra#268).

Written by another session than the change (ADR 104), from ADR 126 (A2a, A2b, O12,
O13) and docs/security.md section 3:

* A2a: an Entra app role (``xomtra.Admin`` above all) gives no role, neither at the
  admin GUI's sign-in nor at the MCP server: without a role given in xomtra only
  ``whoami``.
* A2b: the admin GUI never takes the role of the last active admin, also when two
  admins demote each other at the same moment (real Postgres, two admin GUIs).
* A listing of HA's users in the wrong shape does not renew the directory's age
  (from HA's reply through ``list_ha_users`` to the database).
* The warnings: the directory's age from day 5 (HA sign-in only), active tokens without
  an owner on *MCP tokens*.

The Postgres tests need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), like hacore's.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey
from pydantic import SecretStr

from xomtra_mcp import ha_auth
from xomtra_mcp.access import (
    EntraRoles,
    LastAdminError,
    MemoryAccessStore,
    PostgresAccessStore,
)
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.oidc import EntraOIDC
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.guard import PolicyMiddleware
from xomtra_mcp.identity import identity_from_claims
from xomtra_mcp.policy import Policy
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.tokens import MemoryTokenStore
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha
from xomtra_testing.roles import give_role

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")

TENANT = "00000000-0000-0000-0000-000000000001"
CLIENT = "00000000-0000-0000-0000-000000000002"
BASE = "https://mcp.example.org"
KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})
ADMIN, READER = "xomtra.Admin", "xomtra.Reader"
ORIGIN = {"origin": BASE}


# ---- Entra sign-in to the admin GUI ----------------------------------------------------


class FakeEntra:
    """Entra's token and JWKS endpoints; ID tokens with the given app roles."""

    def __init__(self, oid: str = "user-oid", roles: list[str] | None = None) -> None:
        self.oid = oid
        self.roles = roles if roles is not None else [ADMIN]
        self.nonce = ""

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/discovery/v2.0/keys"):
            return httpx2.Response(200, json={"keys": [KEY.as_dict(private=False)]})
        if request.url.path.endswith("/oauth2/v2.0/token"):
            claims = {
                "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
                "aud": CLIENT,
                "exp": int(time.time()) + 600,
                "iat": int(time.time()),
                "nonce": self.nonce,
                "tid": TENANT,
                "oid": self.oid,
                "name": self.oid,
                "preferred_username": f"{self.oid}@example.org",
                "roles": self.roles,
                "wids": ["62e90394-69f5-4237-9190-012177145e10"],  # Global Administrator
                "groups": ["xomtra.Admin"],
            }
            token = jwt.encode({"alg": "RS256", "kid": "k1"}, claims, KEY)
            return httpx2.Response(200, json={"id_token": token})
        return httpx2.Response(404)


def entra_app(entra: FakeEntra, access: Any, audit: MemoryAuditSink, **kwargs: Any) -> Any:
    s = AdminSettings(
        auth_mode="entra",
        base_url=BASE,  # type: ignore[arg-type]
        entra_tenant_id=TENANT,
        entra_client_id=CLIENT,
        entra_client_secret=SecretStr("secret"),
        admin_session_key=SecretStr("s" * 40),
        **kwargs,
    )
    oidc = EntraOIDC(
        tenant_id=TENANT,
        client_id=CLIENT,
        client_secret="secret",
        redirect_uri=s.redirect_uri,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(entra.handler)),
    )
    return AdminApp(s, data=None, audit=audit, oidc=oidc, access=access).build()


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


async def entra_sign_in(client: httpx2.AsyncClient, entra: FakeEntra) -> httpx2.Response:
    start = await client.get("/admin/login")
    assert start.status_code == 303
    query = parse_qs(urlparse(start.headers["location"]).query)
    entra.nonce = query["nonce"][0]
    return await client.get(
        "/admin/auth/callback", params={"code": "c", "state": query["state"][0]}
    )


def who(oid: str = "user-oid") -> str:
    return f"entra:{TENANT}:{oid}"


APP_ROLE_SETS = [
    [ADMIN],
    [READER],
    [ADMIN, READER],
    ["xomtra.admin"],
    ["Admin", "admin", "xomtra.Administrator"],
]


@pytest.mark.parametrize("roles", APP_ROLE_SETS)
async def test_a2a_app_roles_give_no_session_at_the_admin_gui(roles: list[str]) -> None:
    """ADR 126 A2a: an Entra user with app roles but no role in xomtra is refused."""
    entra, audit, access = FakeEntra(roles=roles), MemoryAuditSink(), MemoryAccessStore()
    async with client_for(entra_app(entra, access, audit)) as client:
        resp = await entra_sign_in(client, entra)
        assert resp.status_code == 403
        assert SESSION_COOKIE not in client.cookies
        for path in ("/admin/", "/admin/access", "/admin/tokens"):
            assert (await client.get(path)).status_code in {302, 303}, path
        again = await entra_sign_in(client, entra)  # nor at the next sign-in
        assert again.status_code == 403
    assert access.principal_role(who()) is None
    assert [u.role for u in access.entra_users()] == [None]
    logins = [r for r in audit.records if r.tool == "admin:login"]
    assert logins
    assert all(r.decision == "denied" for r in logins)
    assert all(ADMIN not in (r.roles or []) for r in audit.records)


async def test_a2a_a_custom_admin_role_setting_gives_nothing_either() -> None:
    """XOMTRA_ADMIN_ROLE named the admin app role before ADR 126 (the setting is gone)."""
    entra, audit, access = FakeEntra(roles=["Custom.Admin"]), MemoryAuditSink(), MemoryAccessStore()
    async with client_for(entra_app(entra, access, audit)) as client:
        assert (await entra_sign_in(client, entra)).status_code == 403
    assert access.principal_role(who()) is None


async def test_a2a_a_reader_stays_a_reader_with_the_admin_app_role() -> None:
    entra, audit, access = FakeEntra(roles=[ADMIN]), MemoryAuditSink(), MemoryAccessStore()
    access.entra_user_seen(who("boss"), "Boss", "boss", None)
    give_role(access, who("boss"), ADMIN, "test")
    access.entra_user_seen(who(), "U", "u", None)
    give_role(access, who(), READER, "boss")
    async with client_for(entra_app(entra, access, audit)) as client:
        assert (await entra_sign_in(client, entra)).status_code == 303
        users = await client.get("/admin/access")
        assert users.status_code == 403  # not the admin page Users
        change = await client.post(
            "/admin/access/role", data={"id": who("boss"), "role": ""}, headers=ORIGIN
        )
        assert change.status_code == 403
    assert access.principal_role(who()) == READER
    assert access.principal_role(who("boss")) == ADMIN
    (login,) = [r for r in audit.records if r.tool == "admin:login"]
    assert login.roles == [READER]
    refused = [(r.tool, r.decision) for r in audit.records if r.tool != "admin:login"]
    assert refused == [("admin:access", "denied"), ("admin:access_role", "denied")]


# ---- Entra at the MCP server -----------------------------------------------------------


def _guard(ident: Any, store: MemoryAccessStore | None) -> PolicyMiddleware:
    return PolicyMiddleware(
        Policy.load(None),
        MemoryAuditSink(),
        lambda: ident,
        CachedReaderFilter(dict),
        EntraRoles(store, ttl=0) if store is not None else None,
    )


ENTRA = {"tid": TENANT, "oid": "g", "roles": [ADMIN], "name": "G"}


@pytest.mark.parametrize(
    "claims",
    [
        ENTRA,
        {"upstream_claims": ENTRA},
        {**ENTRA, "upstream_claims": ENTRA},
        {**ENTRA, "idp": "entra"},
    ],
)
async def test_a2a_mcp_takes_no_role_from_the_entra_token(claims: dict[str, Any]) -> None:
    for store in (MemoryAccessStore(), None):
        who_, access = await _guard(identity_from_claims(claims, []), store)._access()
        assert who_.roles == ()
        assert not access.can_call("ha_overview")
        assert access.can_call("whoami")


@pytest.mark.parametrize(
    "idp",
    [
        f"https://sts.windows.net/{TENANT}/",
        "https://sts.windows.net/00000000-0000-0000-0000-000000000003/",
        "live.com",
    ],
)
@pytest.mark.parametrize("nested", [False, True])
async def test_a2a_an_idp_claim_does_not_turn_entra_roles_into_roles(
    idp: str, nested: bool
) -> None:
    """N268-1 (fixed in #268): FastMCP's Azure proxy hands the verified Entra access
    token's claims to the MCP server and nests a filtered copy (without idp) under
    ``upstream_claims``."""
    claims: dict[str, Any] = {**ENTRA, "idp": idp}
    if nested:
        claims["upstream_claims"] = ENTRA
    store = MemoryAccessStore()
    who_, access = await _guard(identity_from_claims(claims, []), store)._access()
    assert ADMIN not in who_.roles
    assert not access.can_call("ha_overview")


# ---- Postgres ----------------------------------------------------------------------------

ROLES = {"audit_user": "nla_audit", "audit_admin_user": "nla_admin", "ops_user": "nla_ops"}


class Pg:
    def __init__(self, name: str) -> None:
        self.name = name

    def dsn(self, role: str | None = None) -> str:
        import psycopg2.extensions

        assert DSN
        parts = psycopg2.extensions.parse_dsn(DSN)
        parts["dbname"] = self.name
        if role:
            parts["options"] = f"-c role={role}"
        return str(psycopg2.extensions.make_dsn(**parts))

    def gui(self) -> PostgresAccessStore:
        return PostgresAccessStore(self.dsn(ROLES["audit_admin_user"]))

    def rows(self, sql: str, args: tuple[Any, ...] = ()) -> list[Any]:
        import psycopg2

        with closing(psycopg2.connect(self.dsn())) as conn, conn, conn.cursor() as cur:
            cur.execute(sql, args)
            return list(cur.fetchall()) if cur.description else []


@pytest.fixture
def pg() -> Iterator[Pg]:
    psycopg2 = pytest.importorskip("psycopg2")
    from hacore import migrations as mig

    assert DSN
    name = f"nla_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    db = Pg(name)
    params = mig.Params({**ROLES, "audit_db": name}, {"audit_retention_days": 90})
    with closing(psycopg2.connect(db.dsn())) as conn:
        mig.migrate(
            conn, mig.load("audit"), params, lambda n: '"' + n.replace('"', '""') + '"', "t"
        )
    try:
        yield db
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


@needs_pg
async def test_a2a_through_postgres_the_app_role_gives_nothing(pg: Pg) -> None:
    entra, audit = FakeEntra(roles=[ADMIN]), MemoryAuditSink()
    async with client_for(entra_app(entra, pg.gui(), audit)) as client:
        assert (await entra_sign_in(client, entra)).status_code == 403
    assert pg.rows("SELECT role FROM access.entra_user") == [(None,)]
    assert pg.rows("SELECT access.owner_role(%s)", (who(),)) == [(None,)]


@needs_pg
def test_a2b_the_postgres_store_raises_for_the_last_admin(pg: Pg) -> None:
    store = pg.gui()
    store.entra_user_seen(who("a"), "A", "a", None)
    assert give_role(store, who("a"), ADMIN, "setup")
    for role in (READER, None, "x.Energy"):
        with pytest.raises(LastAdminError):
            give_role(store, who("a"), role, "a")
    assert store.principal_role(who("a")) == ADMIN
    assert give_role(store, who("nobody"), READER, "a") is False


def test_a2b_the_memory_store_refuses_like_postgres() -> None:
    """Tests of the GUI run on MemoryAccessStore: it must refuse the same changes."""
    store = MemoryAccessStore()
    store.entra_user_seen(who("a"), "A", "a", None)
    give_role(store, who("a"), ADMIN, "setup")
    store.entra_user_seen(who("off"), "O", "o", None)
    give_role(store, who("off"), ADMIN, "setup")
    store.entra[who("off")].is_active = False
    for role in (READER, None, "x.Energy", "xomtra.admin"):
        with pytest.raises(LastAdminError):
            give_role(store, who("a"), role, "a")
    assert store.principal_role(who("a")) == ADMIN


@needs_pg
async def test_a2b_two_admin_guis_demoting_each_other_at_once(pg: Pg) -> None:
    """Two admins, each in their own browser and admin GUI process, take each other's
    role at the same moment: one change goes through, the other is refused, one admin
    stays. Repeated, so the timing varies."""
    for _ in range(5):
        setup = pg.gui()
        for oid in ("a", "b"):
            setup.entra_user_seen(who(oid), oid, oid, None)
        pg.rows(
            "UPDATE access.entra_user SET role = %s, is_active = true",
            (ADMIN,),
        )
        audits = [MemoryAuditSink(), MemoryAuditSink()]
        entras = [FakeEntra(oid="a", roles=[]), FakeEntra(oid="b", roles=[])]
        apps = [
            entra_app(entra, pg.gui(), audit) for entra, audit in zip(entras, audits, strict=True)
        ]
        async with client_for(apps[0]) as one, client_for(apps[1]) as two:
            assert (await entra_sign_in(one, entras[0])).status_code == 303
            assert (await entra_sign_in(two, entras[1])).status_code == 303
            results = await asyncio.gather(
                one.post("/admin/access/role", data={"id": who("b"), "role": ""}, headers=ORIGIN),
                two.post("/admin/access/role", data={"id": who("a"), "role": ""}, headers=ORIGIN),
            )
        codes = sorted(_outcome(r) for r in results)
        assert codes in (["409", "ok"], ["login", "ok"], ["403", "ok"]), codes
        admins = pg.rows(
            "SELECT count(*) FROM access.entra_user WHERE role = %s AND is_active", (ADMIN,)
        )
        assert admins == [(1,)], codes
        if "409" in codes:
            denied = [r for a in audits for r in a.records if r.tool == "admin:access_role"]
            assert [r.decision for r in denied if r.decision == "denied"] == ["denied"]


def _outcome(resp: httpx2.Response) -> str:
    """ok: the change was done; 409/403: refused; login: the session no longer counts."""
    if resp.status_code == 303:
        return "login" if resp.headers["location"].endswith("/admin/login") else "ok"
    return str(resp.status_code)


@needs_pg
async def test_a2b_a_deactivated_admin_s_session_changes_no_role(pg: Pg) -> None:
    """The signed-in admin was deactivated by the owner of the schema meanwhile: the
    session no longer counts (or the last-admin rule refuses), and the remaining active
    admin keeps the role. The last-admin refusal itself (409, audit) is pinned by the
    concurrent test above and by the store tests."""
    store = pg.gui()
    for oid in ("a", "b"):
        store.entra_user_seen(who(oid), oid, oid, None)
        give_role(store, who(oid), ADMIN, "setup")
    audit = MemoryAuditSink()
    entra = FakeEntra(oid="a", roles=[])
    async with client_for(entra_app(entra, store, audit)) as client:
        assert (await entra_sign_in(client, entra)).status_code == 303
        pg.rows("UPDATE access.entra_user SET is_active = false WHERE principal = %s", (who("a"),))
        resp = await client.post(
            "/admin/access/role", data={"id": who("b"), "role": READER}, headers=ORIGIN
        )
    assert _outcome(resp) in {"403", "409", "login"}
    assert pg.rows("SELECT role FROM access.entra_user WHERE principal = %s", (who("b"),)) == [
        (ADMIN,)
    ]


# ---- HA's user directory in the wrong shape ----------------------------------------------


class FakeHAClient:
    reply: Any = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> FakeHAClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def send_command(self, command: str) -> Any:
        assert command == "config/auth/list"
        return type(self).reply


def _stale(pg: Pg) -> PostgresAccessStore:
    store = pg.gui()
    store.ha_user_seen("a", "A", True)
    store.ha_user_seen("b", "B", False)
    pg.rows("UPDATE access.ha_directory SET listed_at = now() - interval '20 days'")
    return store


def _renewed(pg: Pg) -> bool:
    rows = pg.rows("SELECT now() - listed_at < interval '1 minute' FROM access.ha_directory")
    return bool(rows[0][0])


async def _sync(pg: Pg, monkeypatch: pytest.MonkeyPatch, reply: Any) -> Any:
    """The admin GUI's own path: AdminApp.sync_directory with its HAUserDirectory and
    list_ha_users against a fake HA reply, into the real PostgresAccessStore."""
    # Only behind Ingress the 5-minute listing runs (ADR 126 D, release N+1).
    monkeypatch.setattr(ha_auth, "data_connection", FakeHAClient)
    FakeHAClient.reply = reply

    async def connection() -> tuple[str, str]:
        return "http://ha.invalid", "t"

    settings = _ha_settings(auth_mode="ingress")
    app = AdminApp(settings, data=None, audit=MemoryAuditSink(), access=_stale(pg))
    app._directory = ha_auth.HAUserDirectory(connection, cache_seconds=0)
    return await app.sync_directory()


@needs_pg
@pytest.mark.parametrize(
    "reply",
    [None, {}, {"id": "a"}, "a", 1, [], [None], ["a"], [[]], [{"name": "x"}], [{"ID": "a"}]],
)
async def test_a_wrong_reply_of_ha_renews_nothing(
    pg: Pg, monkeypatch: pytest.MonkeyPatch, reply: Any
) -> None:
    assert await _sync(pg, monkeypatch, reply) is None
    assert not _renewed(pg)
    assert pg.rows("SELECT ha_user_id, is_active, is_admin FROM access.ha_user ORDER BY 1") == [
        ("a", True, True),
        ("b", True, False),
    ]


@needs_pg
async def test_a_real_listing_still_renews(pg: Pg, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control for the tests above: HA's own shape."""
    reply = [
        {"id": "a", "name": "A", "is_owner": True, "is_active": True, "group_ids": []},
        {"id": "b", "name": "B", "is_owner": False, "is_active": False, "group_ids": []},
    ]
    assert await _sync(pg, monkeypatch, reply) == 2
    assert _renewed(pg)
    assert pg.rows("SELECT ha_user_id, is_active, is_admin FROM access.ha_user ORDER BY 1") == [
        ("a", True, True),
        ("b", False, False),
    ]


@needs_pg
@pytest.mark.parametrize("bad_id", [None, 1, "", {"x": 1}, ["a"], True])
async def test_an_entry_with_a_wrong_id_renews_nothing(
    pg: Pg, monkeypatch: pytest.MonkeyPatch, bad_id: Any
) -> None:
    reply = [{"id": "a", "is_owner": True, "is_active": True}, {"id": bad_id}]
    assert await _sync(pg, monkeypatch, reply) is None
    assert not _renewed(pg)
    # The users the partial listing left out keep their state (no deactivation).
    assert pg.rows("SELECT ha_user_id, is_active FROM access.ha_user ORDER BY 1") == [
        ("a", True),
        ("b", True),
    ]


@pytest.mark.parametrize(
    "entry",
    [
        {"id": "a", "is_owner": "false", "group_ids": []},
        {"id": "a", "is_owner": False, "group_ids": "system-admin"},
        {"id": "a", "is_owner": False, "group_ids": "not-system-admin-group"},
        {"id": "a", "is_owner": False, "group_ids": [], "is_active": "false"},
    ],
)
async def test_flags_of_the_wrong_type_give_no_admin_and_no_activity(
    monkeypatch: pytest.MonkeyPatch, entry: dict[str, Any]
) -> None:
    monkeypatch.setattr(ha_auth, "HAClient", FakeHAClient)
    FakeHAClient.reply = [entry]
    users = await ha_auth.list_ha_users("http://ha.invalid", "t")
    assert users is None  # the whole reply is refused (review of #268, M1)


# ---- warnings ------------------------------------------------------------------------------


def _ha_settings(**kwargs: Any) -> AdminSettings:
    return AdminSettings(
        auth_mode=kwargs.pop("auth_mode", "ha"),
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid",
        admin_session_key=SecretStr("s" * 40),
        **kwargs,
    )


@needs_pg
@pytest.mark.parametrize(("days", "warned"), [(0, False), (4.9, False), (5.1, True), (31, True)])
async def test_the_directory_age_warning_reads_the_database(
    pg: Pg, days: float, warned: bool
) -> None:
    """Real ``listed_at`` from Postgres (timestamptz), whatever the session's TimeZone."""
    pg.rows(f"ALTER DATABASE {pg.name} SET timezone = 'Pacific/Kiritimati'")
    pg.rows(
        "UPDATE access.ha_directory SET listed_at = now() - make_interval(secs => %s)",
        (days * 86400,),
    )
    app = AdminApp(_ha_settings(), data=None, audit=MemoryAuditSink(), access=pg.gui())
    note = await app._directory_age_warning()
    assert ("was last read" in note) is warned
    if warned:
        assert f"{int(days)} days" in note


async def test_the_directory_age_warning_names_never() -> None:
    access = MemoryAccessStore()
    access.directory_listed_at = None  # type: ignore[assignment]
    app = AdminApp(_ha_settings(), data=None, audit=MemoryAuditSink(), access=access)
    assert "never" in await app._directory_age_warning()


@pytest.mark.parametrize("mode", ["entra", "ingress"])
async def test_no_directory_age_warning_without_the_ha_sign_in(mode: str) -> None:
    access = MemoryAccessStore()
    access.directory_listed_at = datetime.now(UTC) - timedelta(days=40)
    extra: dict[str, Any] = (
        {
            "entra_tenant_id": TENANT,
            "entra_client_id": CLIENT,
            "entra_client_secret": SecretStr("secret"),
        }
        if mode == "entra"
        else {"ingress_proxy": "192.0.2.10"}
    )
    app = AdminApp(
        _ha_settings(auth_mode=mode, **extra), data=None, audit=MemoryAuditSink(), access=access
    )
    assert await app._directory_age_warning() == ""


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        yield running


class FakeHAHttp:
    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/auth/token":
            return httpx2.Response(
                200,
                json={
                    "access_token": VALID_TOKEN,
                    "refresh_token": "r",
                    "expires_in": 1800,
                    "token_type": "Bearer",
                },
            )
        return httpx2.Response(200)


async def _tokens_page(url: str, store: MemoryTokenStore) -> str:
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url=url,
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("s" * 40),
        ha_require_mfa=False,
    )
    login = ha_auth.HomeAssistantLogin(
        ha_url=url,
        ha_auth_url="https://ha.example.org",
        client_id=settings.client_id,
        redirect_uri=settings.redirect_uri,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(FakeHAHttp().handler)),
    )
    app = AdminApp(
        settings, data=None, audit=MemoryAuditSink(), ha_login=login, tokens=store
    ).build()
    async with client_for(app) as client:
        start = await client.get("/admin/login")
        state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
        done = await client.get("/admin/auth/callback", params={"code": "c", "state": state})
        assert done.status_code == 303
        page = await client.get("/admin/tokens")
        assert page.status_code == 200
        return page.text


def _issue(store: MemoryTokenStore, owner: str | None, **kwargs: Any) -> Any:
    info, _ = store.issue(
        owner="x",
        description="d",
        role=READER,
        created_by=None,
        expires_at=kwargs.pop("expires_at", None),
        user_principal=owner,
    )
    return next(t for t in store.tokens.values() if t.id == info.id)


async def test_ownerless_token_warning_counts_only_active_ownerless_tokens(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True}
    store = MemoryTokenStore()
    _issue(store, "ha:u1")  # has an owner
    _issue(store, None).revoked_at = datetime.now(UTC)  # revoked
    _issue(store, None, expires_at=datetime.now(UTC) - timedelta(days=1))  # expired
    assert "have no owner" not in await _tokens_page(url, store)
    _issue(store, None)
    _issue(store, None, expires_at=datetime.now(UTC) + timedelta(days=3))
    text = await _tokens_page(url, store)
    assert "2 active token(s) have no owner" in text


# ---- N268-1: each of the two layers on its own --------------------------------------------


@pytest.mark.parametrize("idp", ["https://sts.windows.net/x/", "live.com", "ha", "token"])
def test_tid_and_oid_make_an_entra_caller_whatever_the_idp_claim(idp: str) -> None:
    """Layer 1 (identity): the tenant and object id decide, not a claim named idp."""
    for claims in ({**ENTRA, "idp": idp}, {"idp": idp, "upstream_claims": ENTRA}):
        ident = identity_from_claims(claims, [])
        assert ident.idp == "entra"
        assert ident.principal == f"entra:{TENANT}:g"


@pytest.mark.parametrize("idp", ["https://sts.windows.net/x/", "live.com", "Entra", "HA", "x"])
async def test_an_unknown_idp_gets_no_role_from_its_claims(idp: str) -> None:
    """Layer 2 (guard): without tid/oid, any named provider other than ha/token is
    fail-closed, whatever roles its claims carry."""
    from xomtra_mcp.identity import Identity

    ident = Identity(authenticated=True, subject="s", roles=(ADMIN,), idp=idp)
    who_, access = await _guard(ident, MemoryAccessStore())._access()
    assert who_.roles == ()
    assert not access.can_call("ha_overview")
    assert access.can_call("whoami")


@pytest.mark.parametrize("idp", ["ha", "token"])
async def test_xomtra_s_own_claims_keep_their_role(idp: str) -> None:
    """Control: the HA sign-in and personal tokens carry a role xomtra gave."""
    from xomtra_mcp.identity import Identity

    ident = Identity(authenticated=True, subject="s", roles=(READER,), idp=idp)
    who_, _ = await _guard(ident, MemoryAccessStore())._access()
    assert who_.roles == (READER,)
