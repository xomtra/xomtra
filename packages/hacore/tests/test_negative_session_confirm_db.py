"""Independent negative tests of migration audit 0012 (ADR 126 E, C1, C3, C6, C8; RM-043
PR 3b-1, xomtra#274): confirming a pending OAuth connector with its pairing code.

Written by another session than the change (ADR 104), from ADR 126 and the description
of xomtra#274, against a real Postgres:

* ``access.callback_platform`` gives an allowed platform only to a plain ``https`` host
  or to ``http://127.0.0.1`` / ``http://[::1]``: user info, backslashes, the case of the
  scheme, odd ports, other IPv6 forms, ``https://loopback``, percent encoding, control
  characters and other Unicode letters never yield an allowed platform.
* ``access.session_confirm`` (with the review changes b0a85da: the connector of a
  non-admin owner gets exactly the owner's role, also from an admin; no confirmation
  for an owner without a role; the fifth wrong code answers ``revoked``) refuses a
  foreign connector to a Reader (without counting a wrong code), a role other than
  the owner's own to a non-admin, any code that is not
  exactly the six digits bound to this session, a connector older than an hour, a
  callback whose platform is off, removed, look-alike or not loopback, an owner without
  a role, and an admin whose HA directory is 7-30 days old acting as admin; the fifth
  wrong code revokes for good.
* The roles of the MCP server, of ops and any other role get 42501; the admin GUI's
  role cannot write the new columns except through the function.

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser).
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "negconf_mcp", "audit_admin_user": "negconf_gui", "ops_user": "negconf_ops"}
MCP, GUI, OPS = ROLES["audit_user"], ROLES["audit_admin_user"], ROLES["ops_user"]
STRANGER = "negconf_stranger"  # a role without any grant (what PUBLIC gets)
ADMIN, READER = "xomtra.Admin", "xomtra.Reader"
DENIED = "42501"
CODE = "123456"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
FUNCTIONS = (
    "access.callback_platform(text)",
    "access.callback_allowed(text)",
    "access.session_confirm(text, text, text, text, text)",
)
# Entra: owner (Reader), other (Reader), boss (Admin), gone (deactivated Reader).
OWNER, OTHER, BOSS, GONE = "entra:t:owner", "entra:t:other", "entra:t:boss", "entra:t:gone"

pytestmark = [pytest.mark.postgres, needs_pg]


def code_hash(sid: str, code: str) -> str:
    return hashlib.sha256(f"{sid}:{code}".encode()).hexdigest()


class Pg:
    def __init__(self, name: str) -> None:
        self.name = name

    def connect(self) -> Any:
        import psycopg2

        return psycopg2.connect(DSN, dbname=self.name)

    def migrate(self) -> None:
        params = mig.Params({**ROLES, "audit_db": self.name}, {"audit_retention_days": 90})
        with closing(self.connect()) as conn:
            mig.migrate(
                conn, mig.load("audit"), params, lambda n: '"' + n.replace('"', '""') + '"', "t"
            )

    def run(self, role: str | None, sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with closing(self.connect()) as conn, conn, conn.cursor() as cur:
            if role:
                cur.execute(f"SET ROLE {role}")
            cur.execute(sql, args)
            return [tuple(r) for r in cur.fetchall()] if cur.description else []

    def one(self, role: str | None, sql: str, args: tuple[Any, ...] = ()) -> Any:
        return self.run(role, sql, args)[0][0]

    def refused(self, role: str, sql: str, args: tuple[Any, ...] = ()) -> None:
        import psycopg2

        with pytest.raises(psycopg2.Error) as err:
            self.run(role, sql, args)
        assert err.value.pgcode == DENIED, (role, sql, err.value.pgcode)

    def platform(self, uri: str | None) -> Any:
        return self.one(GUI, "SELECT access.callback_platform(%s)", (uri,))

    def allowed(self, uri: str | None) -> bool:
        return self.one(GUI, "SELECT access.callback_allowed(%s)", (uri,)) is True

    def pending(
        self,
        sid: str = "s1",
        *,
        idp: str = "entra",
        subject: str = "t:owner",
        callback: str | None = CLAUDE,
        age: str = "1 minute",
        code: str | None = CODE,
        hash_: str | None = None,
    ) -> None:
        self.run(
            None,
            "INSERT INTO access.session (id, idp, subject, expires_at, created_at, state, "
            "callback, pairing_hash) VALUES (%s, %s, %s, now() + interval '30 days', "
            "now() - %s::interval, 'pending', %s, %s)",
            (sid, idp, subject, age, callback, hash_ or (code and code_hash(sid, code))),
        )

    def confirm(
        self,
        code: str | None = CODE,
        role: str | None = READER,
        by: str | None = OWNER,
        sid: str | None = "s1",
    ) -> str:
        return str(
            self.one(
                GUI, "SELECT access.session_confirm(%s, %s, %s, 'neg', %s)", (sid, code, role, by)
            )
        )

    def state(self, sid: str = "s1") -> tuple[Any, ...]:
        """(state, role, revoked, pairing_failures, pairing_hash kept, confirmed_by)"""
        return self.run(
            None,
            "SELECT state, role, revoked_at IS NOT NULL, pairing_failures, "
            "pairing_hash IS NOT NULL, confirmed_by FROM access.session WHERE id = %s",
            (sid,),
        )[0]

    def untouched(self, sid: str = "s1") -> None:
        assert self.state(sid) == ("pending", None, False, 0, True, None)

    def set_platform(self, host: str, on: bool) -> None:
        assert self.one(GUI, "SELECT access.set_platform(%s, %s, 'neg')", (host, on)) == "ok"

    def people(self) -> None:
        for principal, role in ((OWNER, READER), (OTHER, READER), (BOSS, ADMIN), (GONE, READER)):
            self.run(
                None,
                "INSERT INTO access.entra_user (principal, role) VALUES (%s, %s)",
                (principal, role),
            )
        self.run(
            None, "UPDATE access.entra_user SET is_active = false WHERE principal = %s", (GONE,)
        )

    def ha_people(self, directory_days: float = 0) -> None:
        """HA: a (admin), r (Reader), x (deactivated Reader); directory listed now - days."""
        for uid, admin in (("a", True), ("r", False), ("x", False)):
            self.run(GUI, "SELECT access.ha_user_seen(%s, %s, %s)", (uid, uid, admin))
        self.run(
            None, "UPDATE access.ha_user SET role = %s WHERE ha_user_id IN ('r', 'x')", (READER,)
        )
        listing = [
            {"id": "a", "is_active": True, "is_admin": True},
            {"id": "r", "is_active": True, "is_admin": False},
            {"id": "x", "is_active": False, "is_admin": False},
        ]
        self.run(GUI, "SELECT access.ha_directory_sync(%s::jsonb)", (json.dumps(listing),))
        self.run(
            None,
            "UPDATE access.ha_directory SET listed_at = now() - %s * interval '1 day'",
            (directory_days,),
        )


@pytest.fixture
def pg() -> Iterator[Pg]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"negconf_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in (*ROLES.values(), STRANGER):
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    db = Pg(name)
    db.migrate()
    try:
        yield db
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


# ---- access.callback_platform: one normalisation ---------------------------------------

EXACT = [
    # user info in any form
    ("https://user@claude.ai/cb", None),
    ("https://:@claude.ai/cb", None),
    ("https://claude.ai:443@evil.example/cb", None),
    ("https://claude.ai:@evil.example/cb", None),
    ("http://127.0.0.1@evil.example/cb", None),
    ("http://127.0.0.1:80@evil.example/cb", None),
    ("http://[::1]@evil.example/cb", None),
    # what follows the host is not the host
    ("https://evil.example#@claude.ai/cb", "evil.example"),
    ("https://evil.example?@claude.ai/cb", "evil.example"),
    ("https://evil.example/@claude.ai", "evil.example"),
    # backslashes (WHATWG reads \ as / in special schemes)
    ("https:\\\\claude.ai/cb", None),
    ("https:/\\claude.ai/cb", None),
    ("https:\\/claude.ai/cb", None),
    ("https://claude.ai\\@evil.example/cb", None),
    ("https://evil.example\\.claude.ai/cb", None),
    ("http://127.0.0.1\\@evil.example/cb", None),
    # the case of the scheme, other schemes, missing slashes
    ("Https://claude.ai/cb", None),
    ("hTTp://127.0.0.1/cb", None),
    ("HTTP://[::1]/cb", None),
    ("https:claude.ai/cb", None),
    ("https:/claude.ai/cb", None),
    ("https:////claude.ai/cb", None),
    ("wss://claude.ai/cb", None),
    ("javascript://claude.ai/%0aalert(1)", None),
    ("claude.ai://x", None),
    ("//claude.ai/cb", None),
    # ports
    ("https://claude.ai:65535/cb", "claude.ai"),
    ("https://claude.ai:65536/cb", None),
    ("https://claude.ai:00000/cb", None),
    ("https://claude.ai:000443/cb", None),
    ("https://claude.ai:/cb", None),
    ("https://claude.ai:443:443/cb", None),
    ("https://claude.ai:-443/cb", None),
    ("https://claude.ai:+443/cb", None),
    ("https://claude.ai:0x1bb/cb", None),
    ("https://claude.ai:443evil.example/cb", None),
    ("http://127.0.0.1:0/cb", None),
    ("http://127.0.0.1:65536/cb", None),
    ("http://127.0.0.1:65535/cb", "loopback"),
    ("http://[::1]:8080/cb", "loopback"),
    # IPv6: only [::1] over http
    ("http://[0:0:0:0:0:0:0:1]/cb", None),
    ("http://[::0001]/cb", None),
    ("http://[::ffff:127.0.0.1]/cb", None),
    ("http://[::ffff:7f00:1]/cb", None),
    ("http://[::1%25lo]/cb", None),
    ("http://[::1]evil.example/cb", None),
    ("http://[::1/cb", None),
    ("http://::1/cb", None),
    ("https://[::1]:443/cb", None),
    ("https://[2001:db8::1]/cb", None),
    ("https://[claude.ai]/cb", None),
    # other spellings of a local address, http
    ("http://127.0.0.1./cb", None),
    ("http://127.1/cb", None),
    ("http://2130706433/cb", None),
    ("http://0x7f.0.0.1/cb", None),
    ("http://0177.0.0.1/cb", None),
    ("http://127.0.0.2/cb", None),
    ("http://0.0.0.0/cb", None),
    ("http://localhost/cb", None),
    ("http://LOCALHOST/cb", None),
    ("http://loopback/cb", None),
    ("http://claude.ai/cb", None),
    # the name of the entry over https
    ("https://loopback/cb", None),
    ("https://LoopBack/cb", None),
    ("https://loopback:443/cb", None),
    # percent encoding stays in the host and matches nothing
    ("http://127%2E0.0.1/cb", None),
    ("http://127.0.0.1%2F@evil.example/cb", None),
    ("http://%5B::1%5D/cb", None),
    # whitespace and control characters
    (" https://claude.ai/cb", None),
    ("https://claude.ai\t.evil.example/cb", None),
    ("https://cla\nude.ai/cb", None),
    ("https://claude.ai\r\n.evil.example/cb", None),
    ("https:// claude.ai/cb", None),
]


@pytest.mark.parametrize(("uri", "platform"), EXACT)
def test_callback_platform_exact(pg: Pg, uri: str, platform: str | None) -> None:
    assert pg.platform(uri) == platform


# Never an allowed platform, even with loopback switched on (the browser would go
# elsewhere, or the host only looks like an allowed one).
NEVER = [
    "https://claude%2Eai/cb",
    "https://claude.ai%2Eevil.example/cb",
    "https://%63laude.ai/cb",
    "https://claude.ai%40evil.example/cb",
    "https://claude.ai./cb",
    "https://claude.ai../cb",
    "https://.claude.ai/cb",
    "https://www.claude.ai/cb",
    "https://claude.ai.evil.example/cb",
    "https://evil-claude.ai/cb",
    "https://c1aude.ai/cb",
    "https://loopback./cb",
    "https://127.0.0.1/cb",
    "https://[::1]/cb",
    "https://xn--claude-9za.ai/cb",
    "https://\u0441laude.ai/cb",  # Cyrillic es
    "https://\uff43\uff4c\uff41\uff55\uff44\uff45.\uff41\uff49/cb",  # fullwidth
    "https://claude\u3002ai/cb",  # ideographic full stop
    "https://claude.ai\u200b/cb",  # zero-width space
    "https://claude.ai\u00a0/cb",
    "https://claude.ai\x01.evil.example/cb",
    "https://gr\u00f6k.com/cb",
    "https://gro\u212a.com/cb",  # Kelvin sign: no non-ASCII host at all (c5f4716)
    "https://claude.a\u0130/cb",
    "https://deepseek.com\u2024evil.example/cb",  # one dot leader
]


@pytest.mark.parametrize("uri", NEVER)
def test_never_an_allowed_platform(pg: Pg, uri: str) -> None:
    pg.set_platform("loopback", True)
    assert not pg.allowed(uri), (uri, pg.platform(uri))


def test_dotted_capital_i_is_not_an_i(pg: Pg) -> None:
    uri = "https://claude.a\u0130/cb"
    assert pg.platform(uri) != "claude.ai"
    assert not pg.allowed(uri)


def test_dotted_capital_i_in_an_added_host(pg: Pg) -> None:
    pg.set_platform("mistral.ai", True)
    pg.people()
    pg.pending(callback="https://m\u0130stral.ai/cb")
    assert pg.confirm() == "platform"


def test_a_null_or_odd_callback_is_never_allowed(pg: Pg) -> None:
    pg.set_platform("loopback", True)
    for uri in (None, "", "https://", "http://", "https:///", "http://[]/", "http://[::1]:/"):
        assert not pg.allowed(uri), uri


# ---- session_confirm: who ---------------------------------------------------------------


def test_a_reader_cannot_confirm_a_foreign_connector(pg: Pg) -> None:
    pg.people()
    pg.pending()
    for role in (READER, ADMIN, None):
        assert pg.confirm(by=OTHER, role=role) == "not_allowed"
    pg.untouched()


def test_a_foreign_reader_cannot_burn_the_owners_attempts(pg: Pg) -> None:
    """Wrong codes from someone who may not confirm count nothing (no revocation by a
    stranger) and do not tell a wrong code from a right one."""
    pg.people()
    pg.pending()
    for code in ("000000", "111111", "222222", "333333", "444444", "555555", CODE):
        assert pg.confirm(code=code, by=OTHER) == "not_allowed"
    pg.untouched()
    assert pg.confirm() == "ok"


@pytest.mark.parametrize(
    "by",
    [
        None,
        "",
        "entra:t:nobody",
        "entra:t:owner ",
        " entra:t:owner",
        "ENTRA:t:owner",
        "entra:T:owner",
        "ha:t:owner",
        "t:owner",
        "entra:",
        ":",
        "entra:t:owner:extra",
    ],
)
def test_only_the_exact_owner_principal(pg: Pg, by: str | None) -> None:
    pg.people()
    pg.pending()
    expected = "ok" if by == OWNER else "not_allowed"
    assert pg.confirm(by=by) == expected


def test_a_ha_reader_cannot_confirm_the_connector_of_another(pg: Pg) -> None:
    pg.ha_people()
    pg.pending(idp="ha", subject="a")  # the admin's connector
    assert pg.confirm(by="ha:r") == "not_allowed"
    assert pg.confirm(by="ha:r", role=ADMIN) == "not_allowed"
    pg.untouched()


def test_an_entra_reader_cannot_reach_a_ha_connector_with_the_same_subject(pg: Pg) -> None:
    pg.people()
    pg.ha_people()
    pg.pending(idp="ha", subject="t:owner")
    assert pg.confirm(by=OWNER) == "not_allowed"
    pg.untouched()


# ---- session_confirm: with which role ----------------------------------------------------


def test_the_owner_only_with_their_own_role(pg: Pg) -> None:
    pg.people()
    pg.run(None, "INSERT INTO access.role (name, description) VALUES ('x.Energy', 'neg')")
    pg.pending()
    for role in (ADMIN, "x.Energy", "xomtra.admin", "xomtra.Admin "):
        assert pg.confirm(role=role) in ("not_allowed", "unknown_role"), role
    pg.untouched()


def test_an_owner_with_a_higher_role_cannot_lift_beyond_it(pg: Pg) -> None:
    """An HA admin whose directory is 7-30 days old has Reader now: no Admin for the own
    connector, no foreign connector; with Reader it works."""
    pg.ha_people(directory_days=10)
    pg.pending("own", idp="ha", subject="a")
    pg.pending("foreign", idp="ha", subject="r")
    assert pg.confirm(sid="own", by="ha:a", role=ADMIN) == "not_allowed"
    assert pg.confirm(sid="foreign", by="ha:a", role=READER) == "not_allowed"
    assert pg.confirm(sid="foreign", by="ha:a", role=ADMIN) == "not_allowed"
    pg.untouched("own")
    pg.untouched("foreign")
    assert pg.confirm(sid="own", by="ha:a", role=READER) == "ok"


def test_an_admin_with_a_directory_older_than_30_days_confirms_nothing(pg: Pg) -> None:
    pg.ha_people(directory_days=31)
    pg.pending("own", idp="ha", subject="a")
    pg.pending("foreign", idp="ha", subject="r")
    for sid in ("own", "foreign"):
        for role in (READER, ADMIN):
            assert pg.confirm(sid=sid, by="ha:a", role=role) == "not_allowed"
        pg.untouched(sid)


def test_an_admin_with_a_fresh_directory_confirms_a_foreign_connector(pg: Pg) -> None:
    """The positive control of the two tests above (same people, directory 1 day)."""
    pg.ha_people(directory_days=1)
    pg.pending("foreign", idp="ha", subject="r")
    assert pg.confirm(sid="foreign", by="ha:a", role=READER) == "ok"


def test_a_role_given_by_an_admin_does_not_exceed_the_owner(pg: Pg) -> None:
    """ADR 126 C1 (review of #274, b0a85da): the connector of an owner who is no admin
    gets exactly the owner's role, also when an admin confirms it."""
    pg.people()
    pg.run(None, "INSERT INTO access.role (name, description) VALUES ('x.Energy', 'neg')")
    pg.pending()
    for role in (ADMIN, "x.Energy"):
        assert pg.confirm(by=BOSS, role=role) == "not_allowed", role
    pg.untouched()
    assert pg.confirm(by=BOSS, role=READER) == "ok"
    assert pg.state()[:2] == ("confirmed", READER)


def test_the_cap_is_the_owners_role_now(pg: Pg) -> None:
    """An HA admin whose directory is 7-30 days old is Reader now: an Entra admin cannot
    give their connector Admin; a later promotion of a Reader adds nothing."""
    pg.people()
    pg.ha_people(directory_days=10)
    pg.pending("ha", idp="ha", subject="a")
    assert pg.confirm(sid="ha", by=BOSS, role=ADMIN) == "not_allowed"
    pg.untouched("ha")
    assert pg.confirm(sid="ha", by=BOSS, role=READER) == "ok"
    pg.pending("e")
    assert pg.confirm(sid="e", by=BOSS, role=READER) == "ok"
    pg.run(None, "UPDATE access.entra_user SET role = %s WHERE principal = %s", (ADMIN, OWNER))
    effective = "SELECT access.effective_role(%s, role, state) FROM access.session WHERE id = 'e'"
    assert pg.one(None, effective, (OWNER,)) == READER


def test_an_admin_owner_chooses_any_live_role(pg: Pg) -> None:
    """Positive control: the connector of an admin owner takes the role the admin picks."""
    pg.people()
    pg.pending("r", subject="t:boss")
    pg.pending("a", subject="t:boss")
    assert pg.confirm(sid="r", by=BOSS, role=READER) == "ok"
    assert pg.confirm(sid="a", by=BOSS, role=ADMIN) == "ok"
    assert [pg.state(s)[1] for s in ("r", "a")] == [READER, ADMIN]


def test_unknown_or_deleted_roles(pg: Pg) -> None:
    pg.people()
    pg.run(
        None,
        "INSERT INTO access.role (name, description, deleted_at) VALUES ('x.Old', 'neg', now())",
    )
    pg.pending()
    for role in (None, "", "x.Old", "xomtra.Nobody", "XOMTRA.ADMIN", "xomtra.Admin\n"):
        assert pg.confirm(by=BOSS, role=role) == "unknown_role", role
    pg.untouched()


# ---- session_confirm: owner without a role -----------------------------------------------


def test_a_deactivated_owner_confirms_nothing(pg: Pg) -> None:
    pg.people()
    pg.ha_people()
    pg.pending("e", subject="t:gone")
    pg.pending("h", idp="ha", subject="x")
    assert pg.confirm(sid="e", by=GONE) == "not_allowed"
    assert pg.confirm(sid="h", by="ha:x") == "not_allowed"
    pg.untouched("e")
    pg.untouched("h")


def test_a_connector_of_a_deactivated_owner_has_no_role_even_if_confirmed(pg: Pg) -> None:
    """O1 of the note, fixed in b0a85da: not even an admin confirms the connector of an
    owner without a role (Entra deactivated, HA deactivated, HA without a role)."""
    pg.people()
    pg.ha_people()
    pg.run(GUI, "SELECT access.ha_user_seen('n', 'n', false)")
    for sid, idp, subject in (("e", "entra", "t:gone"), ("h", "ha", "x"), ("n", "ha", "n")):
        pg.pending(sid, idp=idp, subject=subject)
        for role in (READER, ADMIN):
            assert pg.confirm(sid=sid, by=BOSS, role=role) == "not_allowed", (sid, role)
        pg.untouched(sid)


def test_a_ha_user_without_a_role(pg: Pg) -> None:
    pg.ha_people()
    pg.run(GUI, "SELECT access.ha_user_seen('n', 'n', false)")
    pg.pending(idp="ha", subject="n")
    for role in (READER, ADMIN, None):
        assert pg.confirm(by="ha:n", role=role) == "not_allowed"
    pg.untouched()


# ---- session_confirm: the code ----------------------------------------------------------

WRONG = [
    None,
    "",
    "12345",
    "1234567",
    "0123456",
    " 123456",
    "123456 ",
    "123456\n",
    "\t123456",
    "+12345",
    "-12345",
    "12 456",
    "12345a",
    "abcdef",
    "\u0661\u0662\u0663\u0664\u0665\u0666",  # Arabic-Indic 123456
    "\uff11\uff12\uff13\uff14\uff15\uff16",  # fullwidth 123456
    "12345\u0666",
    "123456\u200b",
    "000000",
    "123457",
    "1e5",
    "%",
    "123456' OR '1'='1",
]


@pytest.mark.parametrize("code", WRONG)
def test_any_other_code_is_wrong_and_counted(pg: Pg, code: str | None) -> None:
    pg.people()
    pg.pending()
    assert pg.confirm(code=code) == "wrong_code"
    assert pg.state() == ("pending", None, False, 1, True, None)


@pytest.mark.parametrize(
    "code",
    [
        " 123456",
        "123456\n",
        "0123456",
        "1234567",
        "x123456",
        "\u0661\u0662\u0663\u0664\u0665\u0666",
    ],
)
def test_only_six_ascii_digits_even_with_a_matching_hash(pg: Pg, code: str) -> None:
    """The format is checked, not only the hash (a stored hash of a malformed code)."""
    pg.people()
    pg.pending(hash_=code_hash("s1", code))
    assert pg.confirm(code=code) == "wrong_code"


def test_the_code_is_bound_to_its_session(pg: Pg) -> None:
    pg.people()
    pg.pending("s1", code="111111")
    pg.pending("s2", code="222222")
    pg.pending("s3", hash_=code_hash("s1", "333333"))  # a hash copied from elsewhere
    assert pg.confirm(sid="s1", code="222222") == "wrong_code"
    assert pg.confirm(sid="s2", code="111111") == "wrong_code"
    assert pg.confirm(sid="s3", code="333333") == "wrong_code"
    assert pg.confirm(sid="s3", code=code_hash("s1", "333333")) == "wrong_code"


def test_a_pending_connector_without_a_hash_cannot_be_confirmed(pg: Pg) -> None:
    pg.people()
    pg.pending(code=None)
    for code in (CODE, "", None, "000000"):
        assert pg.confirm(code=code, by=BOSS) == "wrong_code"


def test_the_hash_itself_is_not_a_code(pg: Pg) -> None:
    pg.people()
    pg.pending()
    assert pg.confirm(code=code_hash("s1", CODE)) == "wrong_code"


def test_four_wrong_codes_leave_one_try(pg: Pg) -> None:
    pg.people()
    pg.pending()
    for _ in range(4):
        assert pg.confirm(code="000000") == "wrong_code"
    assert pg.confirm() == "ok"


def test_the_fifth_wrong_code_revokes_whoever_typed_them(pg: Pg) -> None:
    pg.people()
    pg.pending()
    for by in (OWNER, BOSS, OWNER, BOSS):
        assert pg.confirm(code="000000", by=by) == "wrong_code"
    assert pg.confirm(code="000000", by=BOSS, role=ADMIN) == "revoked"
    st = pg.state()
    assert (st[0], st[2], st[3]) == ("pending", True, 5)
    assert pg.one(None, "SELECT revoked_by FROM access.session") == "pairing code"
    for by, role in ((OWNER, READER), (BOSS, ADMIN)):
        assert pg.confirm(by=by, role=role) == "unknown"
    assert pg.state()[3] == 5  # a revoked session counts no more
    assert pg.confirm(code="000000") == "unknown"  # 'revoked' is said once


def test_after_the_fifth_wrong_code_the_right_one_says_nothing(pg: Pg) -> None:
    """The fifth wrong code (a different wrong one) answers revoked; the right code
    afterwards neither confirms nor tells that it was right."""
    pg.people()
    pg.pending()
    for _ in range(4):
        assert pg.confirm(code="000000") == "wrong_code"
    assert pg.confirm(code="111111") == "revoked"
    assert pg.confirm() == "unknown"
    assert pg.state()[0] == "pending"


def test_refusals_before_the_code_do_not_reset_the_count(pg: Pg) -> None:
    pg.people()
    pg.pending()
    for _ in range(4):
        assert pg.confirm(code="000000") == "wrong_code"
    assert pg.confirm(by=OTHER) == "not_allowed"
    assert pg.confirm(role=ADMIN) == "not_allowed"  # right code, wrong role
    assert pg.confirm(by=BOSS, role=ADMIN) == "not_allowed"  # above the owner's role
    assert pg.state()[3] == 4
    assert pg.confirm(code="000000") == "revoked"
    assert pg.state()[2] is True


# ---- session_confirm: time, state, kind --------------------------------------------------


@pytest.mark.parametrize("age", ["61 minutes", "1 hour 1 second", "2 days", "1 year"])
def test_older_than_an_hour(pg: Pg, age: str) -> None:
    pg.people()
    pg.pending(age=age)
    for by, role in ((OWNER, READER), (BOSS, ADMIN)):
        assert pg.confirm(by=by, role=role) == "expired"
    assert pg.confirm(code="000000") == "expired"  # and no count, no revocation
    pg.untouched()


def test_just_under_an_hour_still_works(pg: Pg) -> None:
    pg.people()
    pg.pending(age="59 minutes")
    assert pg.confirm() == "ok"


@pytest.mark.parametrize("state", ["confirmed", "revoked", "Pending", "pending ", ""])
def test_only_a_pending_session(pg: Pg, state: str) -> None:
    pg.people()
    pg.pending()
    pg.run(None, "UPDATE access.session SET state = %s", (state,))
    assert pg.confirm(by=BOSS, role=ADMIN) == "not_pending"
    assert pg.one(None, "SELECT state FROM access.session") == state


@pytest.mark.parametrize("kind", ["admin", "Connector", "connector ", "token"])
def test_only_a_connector(pg: Pg, kind: str) -> None:
    pg.people()
    pg.pending()
    pg.run(None, "UPDATE access.session SET kind = %s", (kind,))
    assert pg.confirm(by=BOSS, role=ADMIN) == "unknown"


@pytest.mark.parametrize("sid", [None, "", "S1", "s1 ", "s%", "s1' OR '1'='1"])
def test_an_unknown_session(pg: Pg, sid: str | None) -> None:
    pg.people()
    pg.pending()
    assert pg.confirm(sid=sid, by=BOSS, role=ADMIN) == "unknown"
    pg.untouched()


# ---- session_confirm: the platform -------------------------------------------------------

REFUSED_CALLBACKS = [
    None,
    "",
    "https://example.org/cb",
    "https://claude.ai./cb",
    "https://www.claude.ai/cb",
    "https://claude.ai.evil.example/cb",
    "https://user@claude.ai/cb",
    "https://evil.example\\@claude.ai/cb",
    "Https://claude.ai/cb",
    "http://claude.ai/cb",
    "https://claude%2Eai/cb",
    "https://\u0441laude.ai/cb",
    "https://127.0.0.1/cb",
    "https://loopback/cb",
    "http://localhost/cb",
    "http://127.0.0.1/cb",  # loopback is off by default
    "http://[::1]:9000/cb",
]


@pytest.mark.parametrize("callback", REFUSED_CALLBACKS)
def test_a_callback_outside_the_platforms(pg: Pg, callback: str | None) -> None:
    pg.people()
    pg.pending(callback=callback)
    for by, role in ((OWNER, READER), (BOSS, ADMIN)):
        assert pg.confirm(by=by, role=role) == "platform"
    pg.untouched()


def test_a_platform_switched_off_or_removed(pg: Pg) -> None:
    pg.people()
    pg.pending("off")
    pg.pending("gone", callback="https://grok.com/cb")
    pg.pending("other", callback="https://claude.com/cb")
    pg.set_platform("claude.ai", False)
    assert pg.one(GUI, "SELECT access.remove_platform('grok.com')") == "ok"
    assert pg.confirm(sid="off", by=BOSS, role=READER) == "platform"
    assert pg.confirm(sid="gone", by=BOSS, role=READER) == "platform"
    assert pg.confirm(sid="other", by=BOSS, role=READER) == "ok"  # positive control


def test_a_platform_switched_off_between_two_tries(pg: Pg) -> None:
    pg.people()
    pg.pending()
    pg.set_platform("claude.ai", False)
    assert pg.confirm() == "platform"
    pg.set_platform("claude.ai", True)
    pg.set_platform("claude.com", True)
    pg.run(None, "UPDATE access.session SET callback = 'https://claude.com/cb'")
    pg.set_platform("claude.com", False)
    assert pg.confirm() == "platform"  # the callback stored at confirmation counts


def test_loopback_on_does_not_open_https_or_other_local_names(pg: Pg) -> None:
    pg.set_platform("loopback", True)
    pg.people()
    for i, cb in enumerate(
        ("https://127.0.0.1/cb", "https://loopback/cb", "http://localhost/cb", "http://127.1/cb")
    ):
        pg.pending(f"s{i}", callback=cb)
        assert pg.confirm(sid=f"s{i}") == "platform", cb
    pg.pending("ok", callback="http://[::1]:1234/cb")
    assert pg.confirm(sid="ok") == "ok"


def test_a_wrong_code_is_refused_before_the_platform_says_anything(pg: Pg) -> None:
    """Without the code nobody learns whether the platform would be allowed."""
    pg.people()
    pg.pending(callback="https://example.org/cb")
    assert pg.confirm(code="000000") == "wrong_code"


# ---- privileges --------------------------------------------------------------------------

CALLS = (
    "SELECT access.callback_platform('https://claude.ai/cb')",
    "SELECT access.callback_allowed('https://claude.ai/cb')",
    "SELECT access.session_confirm('s1', '123456', 'xomtra.Reader', 'u', 'entra:t:owner')",
)


@pytest.mark.parametrize("role", [MCP, OPS, STRANGER])
def test_other_roles_get_42501(pg: Pg, role: str) -> None:
    pg.people()
    pg.pending()
    for sql in CALLS:
        pg.refused(role, sql)
    for sql in (
        "SELECT pairing_hash FROM access.session",
        "SELECT callback FROM access.session",
        "UPDATE access.session SET state = 'confirmed', role = 'xomtra.Admin'",
        "UPDATE access.session SET pairing_hash = NULL",
        "UPDATE access.session SET pairing_failures = 0",
        "INSERT INTO access.session (id, idp, subject, expires_at, state) "
        "VALUES ('z', 'entra', 't:owner', now() + interval '1 day', 'confirmed')",
        "DELETE FROM access.session",
    ):
        pg.refused(role, sql)
    pg.untouched()


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE access.session SET state = 'confirmed'",
        "UPDATE access.session SET role = 'xomtra.Admin'",
        "UPDATE access.session SET pairing_hash = NULL",
        "UPDATE access.session SET pairing_failures = 0",
        "UPDATE access.session SET callback = 'https://claude.ai/x'",
        "UPDATE access.session SET created_at = now()",
        "UPDATE access.session SET confirmed_at = now(), confirmed_by = 'x'",
        "DELETE FROM access.session",
        "CREATE OR REPLACE FUNCTION access.callback_platform(uri text) RETURNS text "
        "LANGUAGE sql AS $$ SELECT 'claude.ai' $$",
        "ALTER FUNCTION access.session_confirm(text, text, text, text, text) RESET search_path",
    ],
)
def test_the_admin_gui_writes_the_confirmation_only_through_the_function(pg: Pg, sql: str) -> None:
    pg.people()
    pg.pending()
    pg.refused(GUI, sql)
    pg.untouched()


def test_no_execute_for_public_and_fixed_search_path(pg: Pg) -> None:
    rows = pg.run(
        None,
        "SELECT p.oid::regprocedure::text, p.prosecdef, p.proconfig, "
        "has_function_privilege('public', p.oid, 'EXECUTE'), r.rolname "
        "FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner "
        "WHERE p.oid = ANY(%s::regprocedure[])",
        (list(FUNCTIONS),),
    )
    assert len(rows) == 3
    for name, secdef, config, public, owner in rows:
        assert public is False, name
        assert config == ["search_path=pg_catalog, pg_temp"], name
        assert owner not in (*ROLES.values(), STRANGER), name
        if "callback_platform" not in name:
            assert secdef is True, name


def test_a_shadow_platform_table_changes_nothing(pg: Pg) -> None:
    """The caller's search_path cannot bring in its own access.platform."""
    pg.people()
    pg.pending(callback="https://evil.example/cb")
    with closing(pg.connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(f"SET ROLE {GUI}")
        cur.execute("CREATE TEMP TABLE platform (host text, enabled boolean)")
        cur.execute("INSERT INTO platform VALUES ('evil.example', true)")
        cur.execute("SET search_path = pg_temp, access, public")
        cur.execute("SELECT access.callback_allowed('https://evil.example/cb')")
        assert cur.fetchone()[0] is False
        cur.execute("SELECT access.session_confirm('s1', %s, %s, 'neg', %s)", (CODE, READER, OWNER))
        assert cur.fetchone()[0] == "platform"


# N274-3, fixed in #274 dd911fc (trigger access.session_guard). A refusal ends the
# attempt; any other database error (a typo, a missing column) propagates instead of
# passing as a refusal.
REFUSALS = (DENIED, "P0001")


def _attempt(pg: Pg, sql: str) -> None:
    import psycopg2

    try:
        pg.run(GUI, sql)
    except psycopg2.Error as err:
        if err.pgcode not in REFUSALS and not str(err.pgcode).startswith("23"):
            raise


def _setup(ok: bool, what: str) -> None:
    """A failed setup is no finding: raise something other than AssertionError."""
    if not ok:
        raise RuntimeError(f"setup failed: {what}")


def test_the_admin_gui_cannot_insert_a_confirmed_connector(pg: Pg) -> None:
    pg.people()
    _attempt(
        pg,
        "INSERT INTO access.session (id, idp, subject, expires_at, kind, state, role, "
        "callback) VALUES ('z', 'entra', 't:owner', now() + interval '30 days', "
        "'connector', 'confirmed', 'xomtra.Admin', 'https://evil.example/cb')",
    )
    confirmed = pg.run(
        None,
        "SELECT 1 FROM access.session WHERE kind = 'connector' AND state = 'confirmed' "
        "AND revoked_at IS NULL",
    )
    assert confirmed == [], "a confirmed connector was written without session_confirm"


def test_the_admin_gui_cannot_undo_the_pairing_revocation(pg: Pg) -> None:
    pg.people()
    pg.pending()
    answers = [pg.confirm(code="000000") for _ in range(5)]
    _setup(answers == ["wrong_code"] * 4 + ["revoked"], f"five wrong codes gave {answers}")
    _attempt(pg, "UPDATE access.session SET revoked_at = NULL, revoked_by = NULL")
    revoked = pg.one(None, "SELECT revoked_at IS NOT NULL FROM access.session WHERE id = 's1'")
    assert revoked is True, "the revocation after the fifth wrong code was undone"


@pytest.mark.parametrize("kind", ["connector", "Admin", "admin ", "token", None])
def test_the_admin_gui_inserts_no_other_kind(pg: Pg, kind: str | None) -> None:
    pg.people()
    cols = "id, idp, subject, expires_at, state, role"
    vals = "'z', 'entra', 't:owner', now() + interval '1 day', 'confirmed', 'xomtra.Admin'"
    if kind is not None:
        cols, vals = f"{cols}, kind", f"{vals}, '{kind}'"
    _attempt(pg, f"INSERT INTO access.session ({cols}) VALUES ({vals})")
    assert pg.run(None, "SELECT kind FROM access.session WHERE id = 'z'") == []


def test_an_admin_session_inserted_by_the_gui_stays_an_admin_session(pg: Pg) -> None:
    """Positive control of the guard, and no way to turn it into a connector."""
    pg.people()
    pg.run(
        GUI,
        "INSERT INTO access.session (id, idp, subject, expires_at, kind) "
        "VALUES ('z', 'entra', 't:boss', now() + interval '1 day', 'admin')",
    )
    pg.refused(GUI, "UPDATE access.session SET kind = 'connector' WHERE id = 'z'")
    assert pg.confirm(sid="z", by=BOSS, role=ADMIN) == "unknown"


def test_a_revocation_is_one_way(pg: Pg) -> None:
    pg.people()
    pg.pending()
    pg.run(GUI, "UPDATE access.session SET revoked_at = now(), revoked_by = 'neg'")
    for sql in (
        "UPDATE access.session SET revoked_at = NULL",
        "UPDATE access.session SET revoked_at = now() + interval '1 year'",
        "UPDATE access.session SET revoked_at = '-infinity'",
    ):
        _attempt(pg, sql)
    assert pg.one(None, "SELECT revoked_at < now() + interval '1 minute' FROM access.session")
    assert pg.confirm() == "unknown"


def test_the_guard_does_not_block_the_functions(pg: Pg) -> None:
    """session_confirm (SECURITY DEFINER) still writes, including the fifth code."""
    pg.people()
    pg.pending("a")
    pg.pending("b")
    assert pg.confirm(sid="a") == "ok"
    answers = [pg.confirm(sid="b", code="000000") for _ in range(5)]
    assert answers[-1] == "revoked"


def test_who_revoked_cannot_be_rewritten(pg: Pg) -> None:
    """N274-4, fixed in #274 73a00c3: the guard keeps revoked_at and revoked_by."""
    pg.people()
    pg.pending()
    answers = [pg.confirm(code="000000") for _ in range(5)]
    _setup(answers[-1] == "revoked", f"five wrong codes gave {answers}")
    for sql in (
        "UPDATE access.session SET revoked_by = 'admin by hand'",
        "UPDATE access.session SET revoked_by = NULL",
        "UPDATE access.session SET revoked_at = revoked_at, revoked_by = 'x'",
    ):
        _attempt(pg, sql)
    assert pg.one(None, "SELECT revoked_by FROM access.session") == "pairing code"
