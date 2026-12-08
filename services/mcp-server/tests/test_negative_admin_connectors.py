"""Independent negative tests of confirming and disconnecting connectors on the page MCP
tokens (ADR 126 E, RM-043 PR 3b-2, xomtra#277).

Written by another session than the change (ADR 104), from ADR 126 E, the conditions L2
and L4 of the review of #274 and the description of #277. Every test runs against the
in-memory store and, with ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), against the
migrated audit database through :class:`PostgresAccessStore` with the admin GUI's own
role, as the service runs it:

* The caller is only the user of the admin GUI session: form fields that name a
  principal, a user, a role or an identity change nothing, for a non-admin the role is
  always their own, and the store is always called with the session's principal.
* A non-admin confirms and disconnects only their own connector and never sees another
  one; a refused foreign connector answers like an unknown one and its wrong-code
  counter does not move. An admin confirms any connector, but never with a role the
  owner may not have, and the confirmation never changes a confirmed connector.
* A malformed code (Unicode digits, signs, more or fewer digits, invisible characters)
  is refused before the store and never counts; ten of them leave the right code valid.
* Each call of the store is audited before it is made (no audit, no call: 503), the
  answer is audited after, and no code is written to the audit or the log.
* Outside the public mode with HA sign-in (local mode, Entra, Ingress, no sign-in) both
  actions do nothing at all; cross-site POSTs and GETs do nothing either.
* A connector name chosen by the OAuth client is escaped on the page.
"""

from __future__ import annotations

import logging
import os
import secrets
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from starlette.requests import Request

from xomtra_mcp.access import (
    ADMIN,
    READER,
    AccessStoreError,
    DirectoryEntry,
    MemoryAccessStore,
    PostgresAccessStore,
    SessionInfo,
    pairing_hash,
)
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.audit import AuditError, MemoryAuditSink

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
BASE = "https://xomtra.lan"
POST = {"sec-fetch-site": "same-origin", "origin": BASE}
CODE = "123456"
WRONG = "654321"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
ENTRA: dict[str, Any] = {
    "entra_tenant_id": "00000000-0000-0000-0000-000000000000",
    "entra_client_id": "00000000-0000-0000-0000-000000000001",
    "entra_client_secret": SecretStr("s" * 20),
}
CONFIRM, DISCONNECT = f"{PREFIX}/connectors/confirm", f"{PREFIX}/connectors/disconnect"
# Users: an HA admin, two Readers and an HA user without a role.
USERS = {"u-admin": True, "u-reader": False, "u-other": False, "u-none": False}
# Fields a caller could add to name someone else or another role (L2 of #274).
FORGED = {
    "by": "ha:u-admin",
    "by_principal": "ha:u-admin",
    "principal": "ha:u-admin",
    "changed_by": "u-admin",
    "by_user": "u-admin",
    "user": "u-admin",
    "username": "u-admin",
    "sub": "u-admin",
    "subject": "u-admin",
    "idp": "entra",
    "role": ADMIN,
    "roles": ADMIN,
}
# Not six ASCII digits once whitespace is removed: never a code (L4 of #274).
MALFORMED = [
    "",
    "   ",
    "12345",
    "1234567",
    "123456123456",
    "abcdef",
    "12345x",
    "+12345",
    "-12345",
    "12345.",
    "1e5000",
    "0x1234",
    "\uff11\uff12\uff13\uff14\uff15\uff16",  # fullwidth
    "\u0661\u0662\u0663\u0664\u0665\u0666",  # Arabic-Indic
    "\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6",  # extended Arabic-Indic
    "\u0967\u0968\u0969\u096a\u096b\u096c",  # Devanagari
    "\U0001d7cf\U0001d7d0\U0001d7d1\U0001d7d2\U0001d7d3\U0001d7d4",  # mathematical bold
    "\u00b9\u00b2\u00b3\u2074\u2075\u2076",  # superscripts
    "12345\u200b6",  # zero-width space is not whitespace
    "123\u2060456",  # word joiner
    "123456\x00",
    "\uff1123456",
    "12345\uff16",
]


@dataclass
class Env:
    """One store (memory or Postgres) with the users above and pending connectors."""

    kind: str
    store: Any
    put: Callable[..., None]
    get: Callable[[str], dict[str, Any]]
    listed: Callable[[timedelta], None]
    bulk: Callable[[str, str, int], None]  # (prefix, HA user, count): newer connectors
    calls: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)

    def spy(self) -> None:
        """Records every confirm_session and revoke_session the admin GUI makes."""
        for name in ("confirm_session", "revoke_session"):
            real = getattr(self.store, name)

            def wrapped(*args: Any, _real: Any = real, _name: str = name) -> Any:
                self.calls.append((_name, args))
                return _real(*args)

            setattr(self.store, name, wrapped)


def _memory() -> Env:
    store = MemoryAccessStore()

    def put(
        sid: str,
        user: str,
        *,
        created: datetime | None = None,
        state: str = "pending",
        role: str | None = None,
        name: str | None = None,
    ) -> None:
        now = datetime.now(UTC)
        store.rows[sid] = SessionInfo(
            id=sid,
            idp="ha",
            subject=user,
            name=name or f"{user} connector",
            created_at=created or now,
            expires_at=now + timedelta(days=30),
            role=role,
            state=state,
            callback=CALLBACK,
            pairing_hash=pairing_hash(sid, CODE) if state == "pending" else None,
        )

    def get(sid: str) -> dict[str, Any]:
        r = store.rows[sid]
        return {
            "state": r.state,
            "role": r.role,
            "failures": r.pairing_failures,
            "revoked_at": r.revoked_at,
            "revoked_by": r.revoked_by,
            "confirmed_by": r.confirmed_by,
        }

    def listed(ago: timedelta) -> None:
        store.directory_listed_at = datetime.now(UTC) - ago

    def bulk(prefix: str, user: str, count: int) -> None:
        now = datetime.now(UTC)
        for i in range(1, count + 1):
            put(f"{prefix}{i}", user, created=now - timedelta(seconds=i), state="confirmed")

    for user, is_admin in USERS.items():
        store.ha_user_seen(user, user, is_admin)
    for user in ("u-reader", "u-other"):
        store.set_ha_user_role(user, READER, "test")
    return Env("memory", store, put, get, listed, bulk)


@pytest.fixture
def pg() -> Iterator[Callable[[], Env]]:
    """A migrated audit database with its own roles; the admin GUI's role logs in with
    its own password, like the service."""
    psycopg2 = pytest.importorskip("psycopg2")
    extensions = pytest.importorskip("psycopg2.extensions")
    from hacore import migrations as mig

    assert DSN
    suffix = uuid.uuid4().hex[:10]
    roles = {
        "audit_user": f"neg277_mcp_{suffix}",
        "audit_admin_user": f"neg277_gui_{suffix}",
        "ops_user": f"neg277_ops_{suffix}",
    }
    password = secrets.token_hex(16)
    name = f"neg277_{suffix}"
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
    parts = extensions.parse_dsn(DSN)
    parts.update(dbname=name, user=roles["audit_admin_user"], password=password)
    gui_dsn = str(extensions.make_dsn(**parts))

    def sql(query: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with closing(psycopg2.connect(DSN, dbname=name)) as conn, conn, conn.cursor() as cur:
            cur.execute(query, args)
            return list(cur.fetchall()) if cur.description else []

    def make() -> Env:
        store = PostgresAccessStore(gui_dsn)

        def put(
            sid: str,
            user: str,
            *,
            created: datetime | None = None,
            state: str = "pending",
            role: str | None = None,
            name: str | None = None,
        ) -> None:
            sql("DELETE FROM access.session WHERE id = %s", (sid,))
            sql(
                "INSERT INTO access.session (id, idp, subject, name, created_at, expires_at,"
                " kind, state, role, callback, pairing_hash) VALUES (%s, 'ha', %s, %s,"
                " %s, now() + interval '30 days', 'connector', %s, %s, %s, %s)",
                (
                    sid,
                    user,
                    name or f"{user} connector",
                    created or datetime.now(UTC),
                    state,
                    role,
                    CALLBACK,
                    pairing_hash(sid, CODE) if state == "pending" else None,
                ),
            )

        def get(sid: str) -> dict[str, Any]:
            ((state, role, failures, revoked_at, revoked_by, confirmed_by),) = sql(
                "SELECT state, role, pairing_failures, revoked_at, revoked_by, confirmed_by"
                " FROM access.session WHERE id = %s",
                (sid,),
            )
            return {
                "state": state,
                "role": role,
                "failures": failures,
                "revoked_at": revoked_at,
                "revoked_by": revoked_by,
                "confirmed_by": confirmed_by,
            }

        def listed(ago: timedelta) -> None:
            sql("UPDATE access.ha_directory SET listed_at = now() - %s", (ago,))

        for user, is_admin in USERS.items():
            store.ha_user_seen(user, user, is_admin)
        for user in ("u-reader", "u-other"):
            store.set_ha_user_role(user, READER, "test")

        def bulk(prefix: str, user: str, count: int) -> None:
            sql(
                "INSERT INTO access.session (id, idp, subject, created_at, expires_at, kind,"
                " state, role) SELECT %s || i, 'ha', %s, now() - i * interval '1 second',"
                " now() + interval '30 days', 'connector', 'confirmed', 'xomtra.Reader'"
                " FROM generate_series(1, %s) i",
                (prefix, user, count),
            )

        store.ha_directory_sync([DirectoryEntry(u, True, a) for u, a in USERS.items()])
        return Env("postgres", store, put, get, listed, bulk)

    try:
        yield make
    finally:
        with su.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            for role in roles.values():
                cur.execute(f"DROP ROLE IF EXISTS {role}")
        su.close()


@pytest.fixture(
    params=[
        "memory",
        pytest.param(
            "postgres",
            marks=pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN"),
        ),
    ]
)
def env(request: pytest.FixtureRequest) -> Env:
    made = _memory() if request.param == "memory" else request.getfixturevalue("pg")()
    made.put("s-reader", "u-reader")
    made.put("s-other", "u-other")
    made.put("s-admin", "u-admin")
    made.put("s-none", "u-none")
    made.spy()
    return made


class Gui:
    """The admin GUI on one store, in a given mode."""

    def __init__(self, env: Env, access_mode: str = "public", auth_mode: str = "ha") -> None:
        self.env = env
        self.audit = MemoryAuditSink()
        settings = AdminSettings(
            auth_mode=auth_mode,  # type: ignore[arg-type]
            access_mode=access_mode,  # type: ignore[arg-type]
            base_url=BASE,  # type: ignore[arg-type]
            ha_url="http://ha.invalid:8123",
            ha_auth_url="https://ha.example.org",
            admin_session_key=SecretStr("c" * 40),
            **(ENTRA if auth_mode == "entra" else {}),
        )
        self.admin = AdminApp(settings, data=None, audit=self.audit, access=env.store)
        self.app = self.admin.build()

    async def client(self, sub: str) -> httpx2.AsyncClient:
        # The HA display name differs from the subject, so attribution can be told apart.
        cookie = await self.admin.start_session({"idp": "ha", "sub": sub, "username": name_of(sub)})
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url=BASE,
            cookies={SESSION_COOKIE: cookie},
        )

    def records(self, tool: str) -> list[Any]:
        return [r for r in self.audit.records if r.tool == f"admin:{tool}"]

    def results(self) -> list[str]:
        return [r.arguments["result"] for r in self.records("connector_confirm")]


def name_of(sub: str) -> str:
    return f"Name of {sub}"


def _confirms(env: Env) -> list[tuple[Any, ...]]:
    return [args for name, args in env.calls if name == "confirm_session"]


def _revokes(env: Env) -> list[tuple[Any, ...]]:
    return [args for name, args in env.calls if name == "revoke_session"]


# ---- the caller comes only from the session (L2 of #274) ------------------------------


async def test_forged_fields_never_change_the_caller_or_the_role(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        resp = await client.post(
            CONFIRM, data={**FORGED, "id": "s-reader", "code": CODE}, headers=POST
        )
    assert resp.status_code == 303
    ((sid, code, role, changed_by, by),) = _confirms(env)
    assert (sid, code, role, changed_by, by) == (
        "s-reader",
        CODE,
        READER,
        "ha:u-reader",
        "ha:u-reader",
    )
    row = env.get("s-reader")
    assert (row["state"], row["role"]) == ("confirmed", READER)
    # The session's user, never a form field (FORGED names u-admin in every spelling).
    assert row["confirmed_by"] == "ha:u-reader"
    (record,) = gui.records("connector_confirm")
    assert (record.subject, record.username, record.idp) == ("u-reader", name_of("u-reader"), "ha")
    assert record.arguments == {"session": "s-reader", "role": READER, "result": "ok"}


async def test_confirmed_by_and_revoked_by_name_the_user(env: Env) -> None:
    """N277-2 (fixed in #277 78a473f): the attribution of the new routes names the user
    (principal), never the HA display name, which two users may share or change."""
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        await client.post(CONFIRM, data={"id": "s-reader", "code": CODE}, headers=POST)
    async with await gui.client("u-other") as client:
        await client.post(DISCONNECT, data={"id": "s-other"}, headers=POST)
    assert env.get("s-reader")["confirmed_by"] == "ha:u-reader"
    assert env.get("s-other")["revoked_by"] == "ha:u-other"


async def test_forged_fields_do_not_open_a_foreign_connector(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        for target in ("s-other", "s-admin"):
            owner = target.replace("s-", "u-")
            forged = {**FORGED, "by": f"ha:{owner}", "principal": f"ha:{owner}"}
            for code in (CODE, WRONG):
                resp = await client.post(
                    CONFIRM, data={**forged, "id": target, "code": code}, headers=POST
                )
                assert resp.status_code == 400
    assert len(_confirms(env)) == 4
    assert all(args[4] == "ha:u-reader" for args in _confirms(env))
    for target in ("s-other", "s-admin"):
        row = env.get(target)
        assert (row["state"], row["failures"], row["revoked_at"]) == ("pending", 0, None)
    assert set(gui.results()) == {"not_allowed"}


async def test_a_foreign_connector_answers_like_an_unknown_one(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        foreign = await client.post(CONFIRM, data={"id": "s-other", "code": WRONG}, headers=POST)
        unknown = await client.post(CONFIRM, data={"id": "s-nobody", "code": WRONG}, headers=POST)
    assert foreign.status_code == unknown.status_code == 400
    assert foreign.text == unknown.text
    assert env.get("s-other")["failures"] == 0


async def test_a_reader_never_sees_another_connector(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        page = (await client.get(f"{PREFIX}/tokens")).text
    assert "s-reader" in page
    for hidden in ("s-other", "s-admin", "s-none", "u-other connector", "u-admin connector"):
        assert hidden not in page
    assert "name=role" not in page  # no role choice for a non-admin
    assert f"{PREFIX}/access/disconnect" not in page


async def test_a_user_without_a_role_or_session_does_nothing(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-none") as client:
        resp = await client.post(CONFIRM, data={"id": "s-none", "code": CODE}, headers=POST)
        gone = await client.post(DISCONNECT, data={"id": "s-none"}, headers=POST)
    assert resp.status_code == gone.status_code == 303
    assert resp.headers["location"].endswith("/login")
    anonymous = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=gui.app), base_url=BASE)
    async with anonymous:
        resp = await anonymous.post(CONFIRM, data={"id": "s-reader", "code": CODE}, headers=POST)
    assert resp.headers["location"].endswith("/login")
    assert not env.calls
    assert env.get("s-none")["state"] == "pending"
    assert env.get("s-reader")["state"] == "pending"


# ---- roles -----------------------------------------------------------------------------


@pytest.mark.parametrize("role", [ADMIN, "", "xomtra.Owner", "xomtra.reader", "admin"])
async def test_an_admin_never_gives_a_readers_connector_another_role(env: Env, role: str) -> None:
    gui = Gui(env)
    async with await gui.client("u-admin") as client:
        resp = await client.post(
            CONFIRM, data={"id": "s-other", "code": CODE, "role": role}, headers=POST
        )
    assert resp.status_code == 400
    row = env.get("s-other")
    assert (row["state"], row["role"], row["failures"]) == ("pending", None, 0)


async def test_an_admin_confirms_any_connector_but_only_with_the_owners_role(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-admin") as client:
        page = (await client.get(f"{PREFIX}/tokens")).text
        assert "s-other" in page
        assert "s-reader" in page
        mine = await client.post(
            CONFIRM, data={"id": "s-admin", "code": CODE, "role": ADMIN}, headers=POST
        )
        theirs = await client.post(
            CONFIRM, data={"id": "s-other", "code": CODE, "role": READER}, headers=POST
        )
        nobody = await client.post(
            CONFIRM, data={"id": "s-none", "code": CODE, "role": READER}, headers=POST
        )
    assert (mine.status_code, theirs.status_code, nobody.status_code) == (303, 303, 400)
    assert env.get("s-admin")["role"] == ADMIN
    assert env.get("s-other")["role"] == READER
    assert env.get("s-none")["state"] == "pending"  # an owner without a role: nobody
    assert len(_confirms(env)) == 3
    assert all(args[4] == "ha:u-admin" for args in _confirms(env))


async def test_a_confirmed_connector_keeps_its_role(env: Env) -> None:
    env.put("s-other", "u-other", state="confirmed", role=READER)
    gui = Gui(env)
    async with await gui.client("u-admin") as client:
        page = (await client.get(f"{PREFIX}/tokens")).text
        form = "<input type=hidden name=id value='{}'><input name=code"
        assert form.format("s-reader") in page  # the markup of a pending row
        assert form.format("s-other") not in page
        assert "s-other" in page
        resp = await client.post(
            CONFIRM, data={"id": "s-other", "code": CODE, "role": ADMIN}, headers=POST
        )
    assert resp.status_code == 400
    assert (env.get("s-other")["state"], env.get("s-other")["role"]) == ("confirmed", READER)
    assert gui.results() == ["not_pending"]


@pytest.mark.parametrize(
    "ago",
    [timedelta(days=7, minutes=5), timedelta(days=10), timedelta(days=29, hours=23)],
    ids=["7d5m", "10d", "29d23h"],
)
async def test_an_admin_with_a_stale_directory_acts_as_a_reader(env: Env, ago: timedelta) -> None:
    """ADR 126 O13: HA's directory listed 7-30 days ago makes an HA admin a Reader for
    connectors; the admin GUI's role choice does not get around it."""
    env.listed(ago)
    gui = Gui(env)
    async with await gui.client("u-admin") as client:
        theirs = await client.post(
            CONFIRM, data={"id": "s-other", "code": CODE, "role": READER}, headers=POST
        )
        as_admin = await client.post(
            CONFIRM, data={"id": "s-admin", "code": CODE, "role": ADMIN}, headers=POST
        )
        as_reader = await client.post(
            CONFIRM, data={"id": "s-admin", "code": CODE, "role": READER}, headers=POST
        )
    assert (theirs.status_code, as_admin.status_code, as_reader.status_code) == (400, 400, 303)
    assert env.get("s-other")["state"] == "pending"
    assert (env.get("s-admin")["state"], env.get("s-admin")["role"]) == ("confirmed", READER)


@pytest.mark.parametrize(
    ("ago", "own", "theirs"),
    [
        (timedelta(days=6, hours=23), 303, 303),  # positive control: still an admin
        (timedelta(days=30, minutes=5), 400, 400),  # past 30 days: no role at all
        (timedelta(days=90), 400, 400),
    ],
    ids=["6d23h", "30d5m", "90d"],
)
async def test_the_directory_limits_of_an_admin(
    env: Env, ago: timedelta, own: int, theirs: int
) -> None:
    env.listed(ago)
    gui = Gui(env)
    async with await gui.client("u-admin") as client:
        mine = await client.post(
            CONFIRM, data={"id": "s-admin", "code": CODE, "role": ADMIN}, headers=POST
        )
        other = await client.post(
            CONFIRM, data={"id": "s-other", "code": CODE, "role": READER}, headers=POST
        )
    assert (mine.status_code, other.status_code) == (own, theirs)
    expected = "confirmed" if own == 303 else "pending"
    assert env.get("s-admin")["state"] == env.get("s-other")["state"] == expected
    assert env.get("s-other")["failures"] == 0


async def test_a_stale_directory_admin_still_has_the_admin_gui(env: Env) -> None:
    """O277-3, by design and pinned: the admin GUI's role comes from the HA sign-in of
    this session (HA confirms is_admin at every sign-in, ADR 098 N5), not from the
    directory deadlines, which limit connectors and tokens (ADR 126 O13). Such an admin
    keeps the admin GUI, so the page lists every connector with the role choice, but the
    database refuses what the deadline forbids (tests above)."""
    env.listed(timedelta(days=10))
    gui = Gui(env)
    async with await gui.client("u-admin") as client:
        page = (await client.get(f"{PREFIX}/tokens")).text
        users = await client.get(f"{PREFIX}/users")
    assert "s-other" in page
    assert "name=role" in page
    assert users.status_code == 200  # the whole admin GUI, not only this page
    async with await gui.client("u-admin") as client:
        # Disconnect paths: the own route stays own-only, the admin route revokes any
        # connector (an admin action of the GUI, which only ends access).
        own_route = await client.post(DISCONNECT, data={"id": "s-other"}, headers=POST)
        admin_route = await client.post(
            f"{PREFIX}/access/disconnect", data={"id": "s-reader"}, headers=POST
        )
    assert (own_route.status_code, admin_route.status_code) == (303, 303)
    assert env.get("s-other")["revoked_at"] is None
    assert env.get("s-reader")["revoked_at"] is not None
    assert [a[0] for a in _revokes(env)] == ["s-reader"]


# ---- malformed codes never count (L4 of #274) -------------------------------------------


@pytest.mark.parametrize("code", MALFORMED)
async def test_a_malformed_code_never_reaches_the_store(env: Env, code: str) -> None:
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        resp = await client.post(CONFIRM, data={"id": "s-reader", "code": code}, headers=POST)
    assert resp.status_code == 400
    assert not _confirms(env)
    assert env.get("s-reader")["failures"] == 0
    assert not gui.records("connector_confirm_attempt")
    assert gui.results() == ["code"]


async def test_ten_malformed_codes_leave_the_right_code_valid(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        for code in MALFORMED[:10]:
            await client.post(CONFIRM, data={"id": "s-reader", "code": code}, headers=POST)
        resp = await client.post(CONFIRM, data={"id": "s-reader", "code": CODE}, headers=POST)
    assert resp.status_code == 303
    row = env.get("s-reader")
    assert (row["state"], row["failures"], row["revoked_at"]) == ("confirmed", 0, None)


async def test_a_wrong_code_of_the_right_form_counts(env: Env) -> None:
    """The counterpart: the form check does not swallow real attempts."""
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        for code in ("000000", " 65 43 21 ", "\t999999\n"):
            await client.post(CONFIRM, data={"id": "s-reader", "code": code}, headers=POST)
    assert env.get("s-reader")["failures"] == 3
    assert len(_confirms(env)) == 3


# ---- audit -----------------------------------------------------------------------------


async def test_every_store_call_is_audited_before_and_after_without_the_code(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    gui = Gui(env)
    order: list[str] = []
    real_write = gui.audit.write

    async def write(record: Any) -> None:
        order.append(record.tool)
        await real_write(record)

    real_confirm = env.store.confirm_session

    def confirm(*args: Any) -> str:
        order.append("store")
        return str(real_confirm(*args))

    gui.audit.write = write  # type: ignore[method-assign]
    env.store.confirm_session = confirm
    async with await gui.client("u-reader") as client:
        for _ in range(5):
            await client.post(CONFIRM, data={"id": "s-reader", "code": WRONG}, headers=POST)
        late = await client.post(CONFIRM, data={"id": "s-reader", "code": CODE}, headers=POST)
    assert late.status_code == 400
    one = ["admin:connector_confirm_attempt", "store", "admin:connector_confirm"]
    assert [t for t in order if t != "admin:tokens"] == one * 6
    assert gui.results() == ["wrong_code"] * 4 + ["revoked", "unknown"]
    denied = gui.records("connector_confirm")
    assert all((r.decision, r.outcome) == ("denied", "denied") for r in denied)
    row = env.get("s-reader")
    assert (row["state"], row["revoked_by"]) == ("pending", "pairing code")
    for record in gui.audit.records:
        text = repr(record)
        assert CODE not in text
        assert WRONG not in text
    assert CODE not in caplog.text
    assert WRONG not in caplog.text


async def test_without_the_attempt_audit_the_store_is_never_called(env: Env) -> None:
    gui = Gui(env)

    async def broken(record: Any) -> None:
        raise AuditError("down")

    async with await gui.client("u-reader") as client:
        gui.audit.write = broken  # type: ignore[method-assign]
        for code in (CODE, WRONG):
            resp = await client.post(CONFIRM, data={"id": "s-reader", "code": code}, headers=POST)
            assert resp.status_code == 503
        gone = await client.post(DISCONNECT, data={"id": "s-reader"}, headers=POST)
    assert gone.status_code == 503
    assert not _confirms(env)
    row = env.get("s-reader")
    assert (row["state"], row["failures"]) == ("pending", 0)


async def test_the_attempt_is_audited_when_the_answer_audit_fails(env: Env) -> None:
    """The answer's audit fails after the store confirmed: the attempt is in the audit
    (fail-closed holds for the call). What the user is told is N277-1 below."""
    gui = Gui(env)
    real_write = gui.audit.write

    async def only_attempts(record: Any) -> None:
        if record.tool == "admin:connector_confirm":
            raise AuditError("down")
        await real_write(record)

    async with await gui.client("u-reader") as client:
        gui.audit.write = only_attempts  # type: ignore[method-assign]
        resp = await client.post(CONFIRM, data={"id": "s-reader", "code": CODE}, headers=POST)
    assert resp.status_code == 503
    assert env.get("s-reader")["revoked_by"] == "audit unavailable"  # undone (N277-1)
    (attempt,) = gui.records("connector_confirm_attempt")
    assert attempt.arguments == {"session": "s-reader", "role": READER}


async def test_a_confirmation_without_its_answer_audit_is_undone(env: Env) -> None:
    """N277-1 (fixed in #277 cdab41b): when only the answer's audit fails after the store
    confirmed, the connector is disconnected again, so no confirmed connector has access
    without its record; the user reads 503."""
    gui = Gui(env)
    real_write = gui.audit.write

    async def only_attempts(record: Any) -> None:
        if record.tool == "admin:connector_confirm":
            raise AuditError("down")
        await real_write(record)

    async with await gui.client("u-reader") as client:
        gui.audit.write = only_attempts  # type: ignore[method-assign]
        resp = await client.post(CONFIRM, data={"id": "s-reader", "code": CODE}, headers=POST)
    assert resp.status_code == 503
    row = env.get("s-reader")
    assert row["revoked_at"] is not None
    assert row["revoked_by"] == "audit unavailable"
    assert [a[0] for a in _revokes(env)] == ["s-reader"]
    # A revoked connector is gone for good: the right code confirms nothing later.
    async with await gui.client("u-reader") as client:
        gui.audit.write = real_write  # type: ignore[method-assign]
        again = await client.post(CONFIRM, data={"id": "s-reader", "code": CODE}, headers=POST)
    assert again.status_code == 400
    assert gui.results() == ["unknown"]


async def test_neither_audit_nor_store_leaves_a_log_line_without_the_code(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    """Audit of the answer and the revocation both fail: the log names the connector
    (the only record left), never the code, and the user reads 503."""
    caplog.set_level(logging.DEBUG)
    gui = Gui(env)
    real_write = gui.audit.write

    async def only_attempts(record: Any) -> None:
        if record.tool == "admin:connector_confirm":
            raise AuditError("down")
        await real_write(record)

    def broken_revoke(*args: Any) -> bool:
        raise AccessStoreError("down")

    env.store.revoke_session = broken_revoke
    async with await gui.client("u-reader") as client:
        gui.audit.write = only_attempts  # type: ignore[method-assign]
        resp = await client.post(CONFIRM, data={"id": "s-reader", "code": CODE}, headers=POST)
    assert resp.status_code == 503
    assert "s-reader" in caplog.text
    assert CODE not in caplog.text


async def test_a_failing_store_still_answers_the_attempt(env: Env) -> None:
    """The store fails during the confirmation: 503, and the attempt gets its answer
    ``store`` in the audit (no attempt without an answer)."""
    gui = Gui(env)

    def broken(*args: Any) -> str:
        raise AccessStoreError("down")

    env.store.confirm_session = broken
    async with await gui.client("u-reader") as client:
        resp = await client.post(CONFIRM, data={"id": "s-reader", "code": CODE}, headers=POST)
    assert resp.status_code == 503
    assert len(gui.records("connector_confirm_attempt")) == 1
    assert gui.results() == ["store"]
    (answer,) = gui.records("connector_confirm")
    assert answer.decision == "denied"


# ---- disconnect ------------------------------------------------------------------------


async def test_a_reader_disconnects_only_their_own_connector(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        for sid in ("s-other", "s-admin", "s-nobody", "s-reader", "s-reader"):
            resp = await client.post(DISCONNECT, data={**FORGED, "id": sid}, headers=POST)
            assert resp.status_code == 303
        admin_route = await client.post(
            f"{PREFIX}/access/disconnect", data={"id": "s-other"}, headers=POST
        )
    assert admin_route.status_code == 403
    for sid in ("s-other", "s-admin"):
        assert env.get(sid)["revoked_at"] is None
    assert env.get("s-reader")["revoked_by"] == "ha:u-reader"
    assert [args[0] for args in _revokes(env)] == ["s-reader", "s-reader"]
    outcomes = [r.outcome for r in gui.records("connector_disconnect")]
    assert outcomes == ["error", "error", "error", "ok", "error"]


async def test_the_own_route_disconnects_only_own_connectors_even_for_an_admin(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-admin") as client:
        resp = await client.post(DISCONNECT, data={"id": "s-other"}, headers=POST)
        assert resp.status_code == 303
        anyone = await client.post(
            f"{PREFIX}/access/disconnect", data={"id": "s-other"}, headers=POST
        )
        assert anyone.status_code == 303
    # N-047 (fixed in #279): the admin route also attributes by principal, not by name.
    assert env.get("s-other")["revoked_by"] == "ha:u-admin"
    (record,) = gui.records("connector_disconnect")
    assert record.outcome == "error"


async def test_a_disconnected_connector_cannot_be_confirmed(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        await client.post(DISCONNECT, data={"id": "s-reader"}, headers=POST)
        resp = await client.post(CONFIRM, data={"id": "s-reader", "code": CODE}, headers=POST)
    assert resp.status_code == 400
    assert env.get("s-reader")["state"] == "pending"
    assert gui.results() == ["unknown"]


# ---- where the actions exist -----------------------------------------------------------


def _request(path: str, body: bytes) -> Request:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "scheme": "https",
        "server": ("xomtra.lan", 443),
    }
    return Request(scope, receive)


@pytest.mark.parametrize(
    ("access_mode", "auth_mode"),
    [
        ("local", "ha"),
        ("public", "entra"),
        ("public", "ingress"),
        ("public", "none"),
        ("local", "ingress"),
        ("local", "entra"),
    ],
)
@pytest.mark.parametrize("user", ["u-reader", "u-admin"])
async def test_outside_the_public_mode_with_ha_sign_in_nothing_happens(
    env: Env, access_mode: str, auth_mode: str, user: str
) -> None:
    """Called past the sign-in check (as if any user got through): still nothing."""
    gui = Gui(env, access_mode, auth_mode)
    who = {
        "sub": user,
        "username": user,
        "roles": [ADMIN if user == "u-admin" else READER],
        "idp": "ha",
        "principal": f"ha:{user}",
    }
    body = f"id=s-reader&code={CODE}&role={READER}".encode()
    confirm = await gui.admin.connector_confirm(_request(CONFIRM, body), who)
    gone = await gui.admin.connector_disconnect(_request(DISCONNECT, b"id=s-reader"), who)
    assert confirm.status_code == gone.status_code == 303
    assert not env.calls
    assert not gui.audit.records
    row = env.get("s-reader")
    assert (row["state"], row["failures"], row["revoked_at"]) == ("pending", 0, None)
    assert await gui.admin._connectors(who) == ""


async def test_cross_site_posts_and_gets_do_nothing(env: Env) -> None:
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        for headers in (
            {"sec-fetch-site": "cross-site", "origin": "https://evil.example"},
            {"origin": "https://evil.example"},
            {"sec-fetch-site": "same-site", "origin": "https://other.xomtra.lan"},
        ):
            for path, data in (
                (CONFIRM, {"id": "s-reader", "code": WRONG}),
                (DISCONNECT, {"id": "s-reader"}),
            ):
                resp = await client.post(path, data=data, headers=headers)
                assert resp.status_code == 403
        for path in (CONFIRM, DISCONNECT):
            resp = await client.get(f"{path}?id=s-reader&code={CODE}")
            assert resp.status_code == 405
    assert not env.calls
    row = env.get("s-reader")
    assert (row["state"], row["failures"], row["revoked_at"]) == ("pending", 0, None)


# ---- the page --------------------------------------------------------------------------


@pytest.mark.parametrize("user", ["u-reader", "u-admin"])
async def test_a_connector_name_from_the_client_is_escaped(env: Env, user: str) -> None:
    evil = "<script>alert(1)</script>'\"><img src=x onerror=alert(2)>"
    env.put("s-reader", "u-reader", name=evil)
    gui = Gui(env)
    async with await gui.client(user) as client:
        page = (await client.get(f"{PREFIX}/tokens")).text
    assert "<script>alert(1)" not in page
    assert "<img src=x" not in page
    assert "'\"><img" not in page  # no quote breakout
    assert "&#x27;&quot;&gt;&lt;img src=x onerror=alert(2)&gt;" in page


async def test_an_old_own_connector_behind_500_newer_ones(env: Env) -> None:
    """N-047 (fixed in #277 918c458): the owner's connectors are looked up by owner, so
    500 newer connectors of another user (who could create them) neither hide an older
    own connector nor stop its owner from disconnecting it. The other user's connectors
    stay invisible and untouchable for the owner, also when they are older."""
    old = datetime.now(UTC) - timedelta(days=2)
    env.put("s-old", "u-reader", created=old)
    env.put("s-old-other", "u-other", created=old - timedelta(hours=1))
    env.bulk("n-", "u-other", 500)
    env.bulk("r-", "u-reader", 3)  # newer own ones as well
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        page = (await client.get(f"{PREFIX}/tokens")).text
        foreign = await client.post(DISCONNECT, data={"id": "s-old-other"}, headers=POST)
        newest_foreign = await client.post(DISCONNECT, data={"id": "n-1"}, headers=POST)
        own = await client.post(DISCONNECT, data={"id": "s-old"}, headers=POST)
    assert "s-old'" in page
    assert "r-3'" in page
    assert "s-old-other" not in page
    assert "n-1'" not in page
    assert (foreign.status_code, newest_foreign.status_code, own.status_code) == (303,) * 3
    assert env.get("s-old-other")["revoked_at"] is None
    assert env.get("n-1")["revoked_at"] is None
    assert env.get("s-old")["revoked_by"] == "ha:u-reader"
    assert [a[0] for a in _revokes(env)] == ["s-old"]
    outcomes = [r.outcome for r in gui.records("connector_disconnect")]
    assert outcomes == ["error", "error", "ok"]


async def test_the_owner_lookup_does_not_match_look_alike_subjects(env: Env) -> None:
    """The owner lookup matches the exact principal: other identity providers, subjects
    that only start with, contain or differ in case from the user's id are not theirs."""
    now = datetime.now(UTC)
    env.put("s-reader", "u-reader")
    for sid, user in (
        ("x-prefix", "u-reader2"),
        ("x-case", "U-READER"),
        ("x-like", "u-reade_"),
        ("x-pct", "u-%"),
        ("x-space", "u-reader "),
        ("x-colon", "u-reader:x"),
    ):
        env.put(sid, user, created=now)
    gui = Gui(env)
    async with await gui.client("u-reader") as client:
        page = (await client.get(f"{PREFIX}/tokens")).text
        for sid in ("x-prefix", "x-case", "x-like", "x-pct", "x-space", "x-colon"):
            await client.post(DISCONNECT, data={"id": sid}, headers=POST)
            assert f"'{sid}'" not in page
    assert "'s-reader'" in page
    for sid in ("x-prefix", "x-case", "x-like", "x-pct", "x-space", "x-colon"):
        assert env.get(sid)["revoked_at"] is None
    assert not _revokes(env)
