"""Independent negative tests of the Python mirror of ``access.callback_platform``
(ADR 126 E; M4 of the review of #272: one normalisation; RM-043 PR 3b-1, xomtra#274).

Written by another session than the change (ADR 104). The memory store and the list of
connectors in the admin GUI use ``xomtra_mcp.platforms.callback_platform``; the
confirmation uses the SQL function. Both must give the same platform for any callback,
above all for callbacks an attacker chooses, and the memory store must refuse what the
SQL function refuses.

Needs ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), like hacore's.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hacore import migrations as mig
from xomtra_mcp.access import EntraUser, MemoryAccessStore, SessionInfo, pairing_hash
from xomtra_mcp.platforms import callback_platform

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "negmir_mcp", "audit_admin_user": "negmir_gui", "ops_user": "negmir_ops"}
GUI = ROLES["audit_admin_user"]

AGREE = [
    "https://claude.ai/api/mcp/auth_callback",
    "https://CLAUDE.AI:443/cb",
    "https://user@claude.ai/cb",
    "https://claude.ai:443@evil.example/cb",
    "https://evil.example#@claude.ai/cb",
    "https://evil.example?@claude.ai/cb",
    "https:\\\\claude.ai/cb",
    "https://claude.ai\\@evil.example/cb",
    "https://evil.example\\.claude.ai/cb",
    "Https://claude.ai/cb",
    "hTTp://127.0.0.1/cb",
    "https://claude.ai:65535/cb",
    "https://claude.ai:65536/cb",
    "https://claude.ai:00000/cb",
    "https://claude.ai:000443/cb",
    "https://claude.ai:/cb",
    "https://claude.ai:443:443/cb",
    "http://127.0.0.1:0/cb",
    "http://[::1]:8080/cb",
    "http://[0:0:0:0:0:0:0:1]/cb",
    "http://[::ffff:127.0.0.1]/cb",
    "http://[::1%25lo]/cb",
    "https://[::1]/cb",
    "https://[2001:db8::1]/cb",
    "http://127.0.0.1./cb",
    "http://localhost/cb",
    "https://loopback/cb",
    "https://LoopBack/cb",
    "https://loopback./cb",
    "https://claude%2Eai/cb",
    "http://127%2E0.0.1/cb",
    " https://claude.ai/cb",
    "https://claude.ai\t.evil.example/cb",
    "https://cla\nude.ai/cb",
    "https://\u0441laude.ai/cb",
    "https://\uff43\uff4c\uff41\uff55\uff44\uff45.\uff41\uff49/cb",
    "https://claude.ai\u200b/cb",
    "https://gro\u212a.com/cb",  # Kelvin sign: k for SQL, Python and the browser
    "",
]

# Callbacks where the two normalisations differ today (findings, strict xfail).
DIFFER = [
    pytest.param(
        "https://claude.a\u0130/cb",
        marks=pytest.mark.xfail(
            strict=True, raises=AssertionError, reason="N274-1: lower() of U+0130"
        ),
        id="dotted-capital-i",
    ),
    pytest.param(
        "https://m\u0130stral.ai/cb",
        marks=pytest.mark.xfail(
            strict=True, raises=AssertionError, reason="N274-1: lower() of U+0130"
        ),
        id="dotted-capital-i-2",
    ),
    pytest.param(
        "https://claude.ai\n",
        marks=pytest.mark.xfail(
            strict=True,
            raises=AssertionError,
            reason="N274-2: Python $ matches before a final newline",
        ),
        id="final-newline",
    ),
    pytest.param(
        "http://127.0.0.1:8080\n",
        marks=pytest.mark.xfail(
            strict=True,
            raises=AssertionError,
            reason="N274-2: Python $ matches before a final newline",
        ),
        id="final-newline-loopback",
    ),
    *[
        pytest.param(
            f"https://claude.ai{ch}x.example/cb",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="N274-2: Python \\s and Postgres [[:space:]] differ",
            ),
            id=f"space-{ord(ch):04x}",
        )
        for ch in ("\u00a0", "\x1c", "\x1f", "\x85")
    ],
]

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture(scope="module")
def sql_platform() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"negmir_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    params = mig.Params({**ROLES, "audit_db": name}, {"audit_retention_days": 90})
    with closing(psycopg2.connect(DSN, dbname=name)) as conn:
        mig.migrate(
            conn, mig.load("audit"), params, lambda n: '"' + n.replace('"', '""') + '"', "t"
        )

    def platform(uri: str) -> Any:
        with closing(psycopg2.connect(DSN, dbname=name)) as conn, conn.cursor() as cur:
            cur.execute(f"SET ROLE {GUI}")
            cur.execute("SELECT access.callback_platform(%s)", (uri,))
            return cur.fetchone()[0]

    try:
        yield platform
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


@pytest.mark.parametrize("uri", [*AGREE, *DIFFER])
def test_python_and_sql_give_the_same_platform(sql_platform: Any, uri: str) -> None:
    assert callback_platform(uri) == sql_platform(uri)


def _memory(callback: str) -> MemoryAccessStore:
    store = MemoryAccessStore()
    now = datetime.now(UTC)
    store.entra["entra:t:o"] = EntraUser("entra:t:o", "O", None, "xomtra.Reader")
    store.rows["p1"] = SessionInfo(
        "p1",
        "entra",
        "t:o",
        None,
        now,
        now + timedelta(days=1),
        role=None,
        state="pending",
        callback=callback,
        pairing_hash=pairing_hash("p1", "123456"),
    )
    return store


@pytest.mark.parametrize(
    "callback",
    [
        "https://claude.ai./cb",
        "https://user@claude.ai/cb",
        "Https://claude.ai/cb",
        "https://loopback/cb",
        "http://127.0.0.1/cb",
        "https://\u0441laude.ai/cb",
        "https://claude.a\u0130/cb",
    ],
)
def test_the_memory_store_refuses_the_same_callbacks(callback: str) -> None:
    store = _memory(callback)
    assert store.confirm_session("p1", "123456", "xomtra.Reader", "u", "entra:t:o") == "platform"


@pytest.mark.parametrize(
    "code",
    ["\u0661\u0662\u0663\u0664\u0665\u0666", "\uff11\uff12\uff13\uff14\uff15\uff16", "123456\n"],
)
def test_the_memory_store_takes_only_ascii_digits(code: str) -> None:
    store = _memory("https://claude.ai/cb")
    store.rows["p1"].pairing_hash = pairing_hash("p1", code)  # even with a matching hash
    assert store.confirm_session("p1", code, "xomtra.Reader", "u", "entra:t:o") == "wrong_code"
