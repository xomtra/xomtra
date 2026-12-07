"""Migration 0012 (ADR 126 E, RM-043 PR 3b): a pending connector is confirmed with its
pairing code (C3, C6), only from an allowed platform (C8), by its owner with their own role
or by an admin with any role (C1); the platform of a callback has one normalisation (M4 of
the review of #272).

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser).
"""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "conf_audit", "audit_admin_user": "conf_admin", "ops_user": "conf_ops"}
MCP, GUI = ROLES["audit_user"], ROLES["audit_admin_user"]
ADMIN, READER = "xomtra.Admin", "xomtra.Reader"

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"conf_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")

    def connect() -> Any:
        return psycopg2.connect(DSN, dbname=name)

    params = mig.Params({**ROLES, "audit_db": name}, {"audit_retention_days": 90})
    with closing(connect()) as conn:
        mig.migrate(
            conn, mig.load("audit"), params, lambda n: '"' + n.replace('"', '""') + '"', "t"
        )
    try:
        yield connect
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def _as(connect: Any, role: str | None, sql: str, args: tuple[Any, ...] = ()) -> list[Any]:
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        if role:
            cur.execute(f"SET ROLE {role}")
        cur.execute(sql, args)
        return list(cur.fetchall()) if cur.description else []


def _allowed(connect: Any, host: str) -> bool:
    return bool(_as(connect, GUI, "SELECT access.platform_allowed(%s)", (host,))[0][0])


OWNER, OTHER, BOSS = "entra:owner", "entra:other", "entra:boss"


def code_hash(sid: str, code: str) -> str:
    return hashlib.sha256(f"{sid}:{code}".encode()).hexdigest()


def _people(pg: Any) -> None:
    for principal, role in ((OWNER, READER), (OTHER, READER), (BOSS, ADMIN)):
        _as(
            pg,
            None,
            "INSERT INTO access.entra_user (principal, role) VALUES (%s, %s)",
            (principal, role),
        )


def _pending(
    pg: Any,
    sid: str = "s1",
    callback: str = "https://claude.ai/api/mcp/auth_callback",
    age: str = "1 minute",
    code: str = "123456",
) -> None:
    _as(
        pg,
        None,
        "INSERT INTO access.session (id, idp, subject, expires_at, created_at, state, "
        "callback, pairing_hash) VALUES (%s, 'entra', 'owner', now() + interval '30 days', "
        "now() - %s::interval, 'pending', %s, %s)",
        (sid, age, callback, code_hash(sid, code)),
    )


def _confirm(
    pg: Any, code: str = "123456", role: str = READER, by: str = OWNER, sid: str = "s1"
) -> str:
    rows = _as(pg, GUI, "SELECT access.session_confirm(%s, %s, %s, 'u', %s)", (sid, code, role, by))
    return str(rows[0][0])


def _state(pg: Any, sid: str = "s1") -> tuple[Any, ...]:
    return tuple(
        _as(
            pg,
            None,
            "SELECT state, role, revoked_at IS NOT NULL, confirmed_by "
            "FROM access.session WHERE id = %s",
            (sid,),
        )[0]
    )


@pytest.mark.parametrize(
    ("uri", "platform"),
    [
        ("https://claude.ai/api/mcp/auth_callback", "claude.ai"),
        ("https://Claude.AI:443/x?y#z", "claude.ai"),
        ("https://grok.com", "grok.com"),
        ("http://127.0.0.1:33418/callback", "loopback"),
        ("http://[::1]/cb", "loopback"),
        ("http://127.0.0.1", "loopback"),
        ("https://127.0.0.1/cb", "127.0.0.1"),
        ("http://claude.ai/cb", None),
        ("https://loopback/cb", None),
        ("https://LOOPBACK/cb", None),
        ("http://loopback/cb", None),
        ("http://localhost:8080/cb", None),
        ("https://[::1]/cb", None),
        ("https://claude.ai@evil.example/cb", None),
        ("https://evil.example\\@claude.ai/cb", None),
        ("https://claude.ai\\evil.example", None),
        ("https:///claude.ai", None),
        ("HTTPS://claude.ai/cb", None),
        ("claude.ai", None),
        ("https://claude.ai:99999/cb", None),
        ("https://claude.ai:0/cb", None),
        ("https://claude.ai\n", None),
        ("https://\u212aaggle.com/cb", None),
        ("https://cl\u0430ude.ai/cb", None),
        ("https://claude.ai%2f@evil.example/cb", None),
        ("https://claude.ai /cb", None),
        ("", None),
        (None, None),
    ],
)
def test_one_platform_per_callback(pg: Any, uri: str | None, platform: str | None) -> None:
    assert _as(pg, GUI, "SELECT access.callback_platform(%s)", (uri,)) == [(platform,)]


def test_the_owner_confirms_with_the_pairing_code(pg: Any) -> None:
    _people(pg)
    _pending(pg)
    assert _confirm(pg) == "ok"
    assert _state(pg) == ("confirmed", READER, False, "u")
    assert _as(pg, None, "SELECT pairing_hash FROM access.session") == [(None,)]
    assert _confirm(pg) == "not_pending"


def test_a_wrong_code_is_refused_and_the_fifth_revokes(pg: Any) -> None:
    _people(pg)
    _pending(pg)
    for code in ("654321", "12345", "1234567", "123456\n"):
        assert _confirm(pg, code=code) == "wrong_code", code
    assert _confirm(pg, code="") == "revoked"  # the fifth, so it can be audited
    assert _state(pg)[2] is True  # revoked after five wrong codes
    assert _confirm(pg) == "unknown"


def test_only_a_pending_session_younger_than_an_hour(pg: Any) -> None:
    _people(pg)
    _pending(pg, age="61 minutes")
    assert _confirm(pg) == "expired"
    assert _state(pg)[0] == "pending"


@pytest.mark.parametrize(
    "callback",
    [
        "https://example.org/cb",
        "https://c1aude.ai/cb",
        "https://claude.ai.example.com/cb",
        "http://claude.ai/cb",
        "https://loopback/cb",
        "http://127.0.0.1:9000/cb",
        "http://localhost/cb",
        None,
    ],
)
def test_only_an_allowed_platform(pg: Any, callback: str | None) -> None:
    _people(pg)
    _pending(pg, callback=callback)  # type: ignore[arg-type]
    assert _confirm(pg) == "platform"
    assert _state(pg)[0] == "pending"


def test_local_apps_once_switched_on(pg: Any) -> None:
    _people(pg)
    _pending(pg, callback="http://127.0.0.1:9000/cb")
    _as(pg, GUI, "SELECT access.set_platform('loopback', true, 'adm')")
    assert _confirm(pg) == "ok"


def test_a_switched_off_platform(pg: Any) -> None:
    _people(pg)
    _pending(pg)
    _as(pg, GUI, "SELECT access.set_platform('claude.ai', false, 'adm')")
    assert _confirm(pg) == "platform"


def test_who_confirms_with_which_role(pg: Any) -> None:
    _people(pg)
    _pending(pg)
    assert _confirm(pg, by=OTHER) == "not_allowed"  # C3: a Reader, not the owner
    assert _confirm(pg, by="entra:nobody") == "not_allowed"
    assert _confirm(pg, by=None) == "not_allowed"  # type: ignore[arg-type]
    assert _confirm(pg, role=ADMIN) == "not_allowed"  # C1: the owner only with own role
    assert _confirm(pg, role="xomtra.Nobody") == "unknown_role"
    assert _state(pg)[0] == "pending"
    # HLD 9: the connector of an owner who is no admin gets the owner's role, also when
    # an admin confirms it; a later promotion of the owner adds nothing.
    assert _confirm(pg, role=ADMIN, by=BOSS) == "not_allowed"
    assert _confirm(pg, role=READER, by=BOSS) == "ok"
    _as(pg, None, "UPDATE access.entra_user SET role = %s WHERE principal = %s", (ADMIN, OWNER))
    assert _as(
        pg, None, "SELECT access.effective_role(%s, role, state) FROM access.session", (OWNER,)
    ) == [(READER,)]


def test_an_admin_chooses_the_role_of_an_admins_connector(pg: Any) -> None:
    _people(pg)
    _as(pg, None, "UPDATE access.entra_user SET role = %s WHERE principal = %s", (ADMIN, OWNER))
    _pending(pg)
    assert _confirm(pg, role=READER) == "ok"
    _pending(pg, sid="s2")
    assert _confirm(pg, sid="s2", role=ADMIN, by=BOSS) == "ok"
    assert _state(pg, "s2")[:2] == ("confirmed", ADMIN)


def test_a_deactivated_owner_confirms_nothing(pg: Any) -> None:
    _people(pg)
    _pending(pg)
    _as(pg, None, "UPDATE access.entra_user SET is_active = false WHERE principal = %s", (OWNER,))
    assert _confirm(pg) == "not_allowed"


def test_a_revoked_or_admin_session_is_unknown(pg: Any) -> None:
    _people(pg)
    _pending(pg)
    _as(pg, None, "UPDATE access.session SET revoked_at = now()")
    assert _confirm(pg) == "unknown"
    _pending(pg, sid="s2")
    _as(pg, None, "UPDATE access.session SET kind = 'admin' WHERE id = 's2'")
    assert _confirm(pg, sid="s2") == "unknown"


def test_only_the_admin_gui_confirms(pg: Any) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    for role in (MCP, ROLES["ops_user"]):
        for sql in (
            "SELECT access.session_confirm('s1', '123456', 'xomtra.Reader', 'u', 'entra:x')",
            "SELECT access.callback_platform('https://claude.ai')",
            "SELECT access.callback_allowed('https://claude.ai')",
        ):
            with pytest.raises(psycopg2.Error) as err:
                _as(pg, role, sql)
            assert err.value.pgcode == "42501", (role, sql)


def test_the_gui_role_creates_no_connector_and_undoes_no_revocation(pg: Any) -> None:
    """N274-3: directly, the admin GUI's role inserts only its own sign-in sessions."""
    psycopg2 = pytest.importorskip("psycopg2")
    insert = (
        "INSERT INTO access.session (id, idp, subject, expires_at, kind, state, role) "
        "VALUES (%s, 'entra', 'owner', now() + interval '1 day', %s, 'confirmed', %s)"
    )
    with pytest.raises(psycopg2.Error) as err:
        _as(pg, GUI, insert, ("c1", "connector", ADMIN))
    assert err.value.pgcode == "42501"
    _as(pg, GUI, insert, ("a1", "admin", None))
    _pending(pg)
    _as(pg, GUI, "UPDATE access.session SET revoked_at = now(), revoked_by = 'u'")
    with pytest.raises(psycopg2.Error) as err:
        _as(pg, GUI, "UPDATE access.session SET revoked_at = NULL WHERE id = 's1'")
    assert err.value.pgcode == "42501"
    with pytest.raises(psycopg2.Error) as err:
        _as(pg, GUI, "UPDATE access.session SET revoked_by = 'x' WHERE id = 's1'")
    assert err.value.pgcode == "42501"
