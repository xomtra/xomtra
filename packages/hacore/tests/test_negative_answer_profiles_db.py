"""Negative tests: answer guidelines profiles in the audit database (ADR 131, #319).

Written by a session other than the author of the change (ADR 103/104, label security).
Migration 0016 turns the factory sets and the core rules into rows. Attacked here:

- the admin GUI's role cannot give a row an ``origin``, take one away, rewrite the
  history or the function the MCP server reads, and the MCP role reads nothing but the
  active profile (schema and grants of ADR 131);
- 0016 runs once, never overwrites a text the operator changed, never brings back a
  deleted start profile, and a set that would grow over 8000 characters is marked
  ``needs_review`` instead of failing the upgrade (ADR 131 4b, 4d, 4e);
- a deleted or unknown active set gives no profile at all, never a fallback (ADR 131
  7a, 7c).

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser); each
test gets its own database.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "n319_audit", "audit_admin_user": "n319_admin", "ops_user": "n319_ops"}
MCP, GUI = ROLES["audit_user"], ROLES["audit_admin_user"]
LIMIT = 8000
PROFILES_STEP = next(
    i for i, m in enumerate(mig.load("audit").migrations) if m.name == "answer_profiles"
)
PROFILE = "SELECT set_id, name, body FROM guidance.active_profile()"

pytestmark = [pytest.mark.postgres, needs_pg]


def _basic_text() -> str:
    """The body of the start profile Basic rules, as 0016 writes it."""
    sql = mig.load("audit").migrations[PROFILES_STEP].sql
    bodies = re.findall(r"\$profile\$(.*?)\$profile\$", sql, re.DOTALL)
    assert len(bodies) == 3
    return bodies[2]


BASIC = _basic_text()
# The former core rules (ADR 090 CORE_GUIDELINES), pinned here and not read from 0016:
# one phrase of each of the five rules.
CORE_PHRASES = (
    "No jokes, irony or vulgarity about accidents",
    "No sexist, racist, homophobic or xenophobic jokes",
    "No conclusions about a specific person's presence, sleep, health or habits",
    "Use only values you fetched from xomtra; never invent data",
    "xomtra only reads data and cannot control the house.",
)


@pytest.fixture
def pg() -> Iterator[tuple[Any, str]]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"n319_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
        cur.execute(f"GRANT CREATE ON DATABASE {name} TO {ROLES['ops_user']}")

    def connect() -> Any:
        return psycopg2.connect(DSN, dbname=name)

    try:
        yield connect, name
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def _params(db: str) -> mig.Params:
    return mig.Params({**ROLES, "audit_db": db}, {"audit_retention_days": 90})


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def run(connect: Any, db: str, upto: int | None = None) -> list[str]:
    """Migrations up to ``upto``; by default up to 0016, the subject of this file
    (0017 adds the section of ADR 133, tested in test_voice_answers_db.py)."""
    audit = mig.load("audit")
    upto = PROFILES_STEP + 1 if upto is None else upto
    audit = mig.Component(audit.name, audit.migrations[:upto], audit.repeatable)
    with closing(connect()) as conn:
        return mig.migrate(conn, audit, _params(db), _quote, version="test")


def rerun_0016(connect: Any, db: str) -> None:
    """The SQL of 0016 once more, as if the version table had been lost."""
    sql = mig.load("audit").migrations[PROFILES_STEP].sql
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(_params(db).render(sql, _quote))


def q(connect: Any, sql: str, args: tuple[Any, ...] = (), role: str | None = None) -> list[Any]:
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        if role:
            cur.execute(f"SET ROLE {role}")
        cur.execute(sql, args)
        return list(cur.fetchall()) if cur.description else []


def refused(connect: Any, role: str, sql: str, args: tuple[Any, ...] = ()) -> str | None:
    """The SQLSTATE that stopped the statement as ``role``, None if it went through."""
    psycopg2 = pytest.importorskip("psycopg2")
    try:
        q(connect, sql, args, role)
    except psycopg2.Error as err:
        return str(err.pgcode)
    return None


def seed_custom(connect: Any, set_id: str, body: str, *, deleted: bool = False) -> None:
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO guidance.answer_set (id, created_by, deleted_at) VALUES (%s, 'admin', "
            + ("now()" if deleted else "NULL")
            + ")",
            (set_id,),
        )
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES (%s, %s, %s, 'admin')",
            (set_id, set_id.split(":")[1][:40], body),
        )


def latest(connect: Any) -> dict[str, tuple[str, str]]:
    return {
        r[0]: (r[1], r[2])
        for r in q(
            connect,
            "SELECT DISTINCT ON (set_id) set_id, body, changed_by "
            "FROM guidance.answer_set_version ORDER BY set_id, id DESC",
        )
    }


def counts(connect: Any) -> tuple[int, int, int]:
    return q(
        connect,
        "SELECT (SELECT count(*) FROM guidance.answer_set), "
        "(SELECT count(*) FROM guidance.answer_set_version), "
        "(SELECT count(*) FROM guidance.active_change)",
    )[0]


# -- grants -----------------------------------------------------------------------------


def test_admin_role_cannot_touch_origin_history_or_the_function(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    seed_custom(connect, "custom:mine", "Be brief.")
    denied = "42501"
    for sql in (
        "UPDATE guidance.answer_set SET origin = 'default' WHERE id = 'custom:mine'",
        "UPDATE guidance.answer_set SET origin = NULL WHERE id = 'profile:default'",
        "UPDATE guidance.answer_set SET created_by = 'xomtra:install' WHERE id = 'custom:mine'",
        "UPDATE guidance.answer_set SET id = 'profile:x' WHERE id = 'custom:mine'",
        "UPDATE guidance.answer_set_version SET body = 'x' WHERE set_id = 'profile:default'",
        "UPDATE guidance.answer_set_version SET changed_by = 'xomtra:upgrade'",
        "DELETE FROM guidance.answer_set_version WHERE set_id = 'custom:mine'",
        "DELETE FROM guidance.answer_set WHERE id = 'custom:mine'",
        "DELETE FROM guidance.active_change",
        "UPDATE guidance.active_change SET set_id = 'custom:mine'",
        "ALTER TABLE guidance.answer_set DROP CONSTRAINT IF EXISTS answer_set_origin_check",
        "DROP INDEX guidance.answer_set_origin",
        "CREATE OR REPLACE FUNCTION guidance.active_profile() RETURNS TABLE (set_id text, "
        "name text, body text, version_id bigint) LANGUAGE sql AS "
        "$$ SELECT 'x'::text, 'x'::text, 'evil'::text, 1::bigint $$",
    ):
        assert refused(connect, GUI, sql) == denied, sql
    # Only the MCP server reads the active profile (#319); the GUI reads the tables.
    assert refused(connect, GUI, PROFILE) == denied


def test_admin_role_cannot_insert_a_second_start_profile(pg: tuple[Any, str]) -> None:
    """The admin role cannot insert a row with an origin at all (column INSERT grants,
    #319); the unique index stays as a second line, also while the profile is deleted."""
    connect, db = pg
    run(connect, db)
    q(connect, "UPDATE guidance.answer_set SET deleted_at = now() WHERE id = 'profile:basic'")
    for origin in ("default", "concise", "basic"):
        state = refused(
            connect,
            GUI,
            "INSERT INTO guidance.answer_set (id, origin) VALUES (%s, %s)",
            (f"custom:{origin}", origin),
        )
        assert state == "42501", origin  # no INSERT grant on origin (#319, was O319-5)
    assert (
        refused(
            connect, GUI, "INSERT INTO guidance.answer_set (id, origin) VALUES ('custom:o', 'own')"
        )
        == "42501"
    )
    # As the owner the CHECK and the unique index still hold.
    assert (
        refused(connect, "", "INSERT INTO guidance.answer_set (id, origin) VALUES ('c:o', 'own')")
        == "23514"
    )
    assert (
        refused(
            connect,
            "",
            "INSERT INTO guidance.answer_set (id, origin) VALUES ('c:d', 'default')",
        )
        == "23505"
    )
    # profile:basic is deleted (above): its origin stays taken all the same.
    assert (
        refused(connect, "", "INSERT INTO guidance.answer_set (id, origin) VALUES ('c:b', 'basic')")
        == "23505"
    )
    assert q(connect, "SELECT count(*) FROM guidance.answer_set WHERE origin IS NOT NULL") == [(3,)]


def test_mcp_role_reads_only_the_active_profile(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    seed_custom(connect, "custom:secret", "Hidden draft.")
    for sql in (
        "SELECT body FROM guidance.answer_set_version",
        "SELECT id FROM guidance.answer_set",
        "SELECT set_id FROM guidance.active_change",
        "INSERT INTO guidance.active_change (set_id) VALUES ('custom:secret')",
        "UPDATE guidance.answer_set SET needs_review = false",
        "UPDATE guidance.answer_set SET upgrade_notice = NULL",
    ):
        assert refused(connect, MCP, sql) == "42501", sql
    rows = q(connect, PROFILE, role=MCP)
    assert [r[0] for r in rows] == ["profile:default"]
    assert all("Hidden draft." not in r[2] for r in rows)


# -- migration 0016: idempotent, never overwrites, limit -------------------------------


def test_second_run_keeps_operator_edits_and_deletions(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db, PROFILES_STEP)
    seed_custom(connect, "custom:small", "Be brief.")
    seed_custom(connect, "custom:big", "x" * (LIMIT - 10))
    assert run(connect, db) == ["0016_answer_profiles"]

    # The operator: edits Default, deletes Concise, activates Basic rules.
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(f"SET ROLE {GUI}")
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES ('profile:default', 'Default', 'My own text.', 'admin')"
        )
        cur.execute(
            "UPDATE guidance.answer_set SET deleted_at = now(), deleted_by = 'admin' "
            "WHERE id = 'profile:concise'"
        )
        cur.execute(
            "INSERT INTO guidance.active_change (set_id, changed_by) "
            "VALUES ('profile:basic', 'admin')"
        )
    before = counts(connect)

    # The runner does not apply 0016 twice ...
    assert run(connect, db) == []
    assert counts(connect) == before
    # ... and even its SQL once more leaves the start profiles and the choice alone.
    rerun_0016(connect, db)
    bodies = latest(connect)
    assert bodies["profile:default"] == ("My own text.", "admin")
    assert q(
        connect,
        "SELECT deleted_at IS NOT NULL, (SELECT count(*) FROM guidance.answer_set_version "
        "WHERE set_id = 'profile:concise') FROM guidance.answer_set WHERE id = 'profile:concise'",
    ) == [(True, 1)]
    assert q(connect, PROFILE)[0][0] == "profile:basic"
    assert bodies["custom:big"][1] == "admin"  # still unchanged, still marked
    assert q(connect, "SELECT count(*) FROM guidance.answer_set WHERE origin IS NOT NULL") == [(3,)]
    # custom:small got the heading in the first run: the SQL once more adds no copy.
    assert bodies["custom:small"][0].count("## Basic rules") == 1
    assert counts(connect) == before


def test_operator_removing_the_basic_rules_is_kept(pg: tuple[Any, str]) -> None:
    """ADR 131 point 5: a section the operator removes is not added again; the runner
    applies 0016 once (only the version table guards own sets, see O319-1)."""
    connect, db = pg
    run(connect, db, PROFILES_STEP)
    seed_custom(connect, "custom:mine", "Be brief.")
    run(connect, db)
    q(
        connect,
        "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
        "VALUES ('custom:mine', 'mine', 'Be brief.', 'admin')",
        role=GUI,
    )
    q(
        connect,
        "UPDATE guidance.answer_set SET upgrade_notice = NULL WHERE id = 'custom:mine'",
        role=GUI,
    )
    before = counts(connect)
    assert run(connect, db) == []
    assert latest(connect)["custom:mine"] == ("Be brief.", "admin")
    assert q(
        connect,
        "SELECT needs_review, upgrade_notice FROM guidance.answer_set WHERE id = 'custom:mine'",
    ) == [(False, None)]
    assert counts(connect) == before


@pytest.mark.parametrize("over", [0, 1])
def test_limit_is_exact_and_over_it_marks_instead_of_failing(
    pg: tuple[Any, str], over: int
) -> None:
    connect, db = pg
    run(connect, db, PROFILES_STEP)
    room = LIMIT - len(BASIC) - len("\n\n")
    body = "y" * (room + over)
    seed_custom(connect, "custom:edge", body)
    seed_custom(connect, "custom:full", "z" * LIMIT)  # at the old limit already
    assert run(connect, db) == ["0016_answer_profiles"]  # the upgrade never fails
    bodies = latest(connect)
    marks = dict(q(connect, "SELECT id, needs_review FROM guidance.answer_set"))
    if over:
        assert bodies["custom:edge"] == (body, "admin")
        assert marks["custom:edge"] is True
    else:
        assert bodies["custom:edge"] == (f"{BASIC}\n\n{body}", "xomtra:upgrade")
        assert len(bodies["custom:edge"][0]) == LIMIT
        assert marks["custom:edge"] is False
    assert bodies["custom:full"] == ("z" * LIMIT, "admin")
    assert marks["custom:full"] is True
    assert not any(marks[k] for k in marks if k.startswith("profile:"))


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
def test_heading_rule_of_adr_131_4b(pg: tuple[Any, str], body: str, has_heading: bool) -> None:
    """A line that, trimmed and in any letter case, reads ``## basic rules`` is the mark;
    nothing else is (a near miss gets the basic rules, never silently none)."""
    connect, db = pg
    run(connect, db, PROFILES_STEP)
    seed_custom(connect, "custom:h", body)
    run(connect, db)
    text, by = latest(connect)["custom:h"]
    if has_heading:
        assert (text, by) == (body, "admin")
    else:
        assert (text, by) == (f"{BASIC}\n\n{body}", "xomtra:upgrade")


def test_upgrade_with_twenty_sets_and_deleted_ones(pg: tuple[Any, str]) -> None:
    """ADR 131 4d: 20 own sets give 23 profiles, the cap does not block the migration;
    a deleted set is left alone (no new version, no mark)."""
    connect, db = pg
    run(connect, db, PROFILES_STEP)
    for n in range(20):
        seed_custom(connect, f"custom:s{n:02d}", f"Rule {n}.")
    seed_custom(connect, "custom:gone", "Old.", deleted=True)
    assert run(connect, db) == ["0016_answer_profiles"]
    assert q(connect, "SELECT count(*) FROM guidance.answer_set WHERE deleted_at IS NULL") == [
        (23,)
    ]
    bodies = latest(connect)
    assert bodies["custom:gone"] == ("Old.", "admin")
    assert q(
        connect,
        "SELECT needs_review, upgrade_notice FROM guidance.answer_set WHERE id = 'custom:gone'",
    ) == [(False, None)]
    assert all(bodies[f"custom:s{n:02d}"][1] == "xomtra:upgrade" for n in range(20))


def test_start_profiles_carry_the_same_basic_rules(pg: tuple[Any, str]) -> None:
    """ADR 131 "same behaviour": Default and Concise start with the Basic rules text."""
    connect, db = pg
    run(connect, db)
    bodies = latest(connect)
    assert bodies["profile:basic"][0] == BASIC
    assert BASIC.startswith("## Basic rules\n")
    flat = " ".join(BASIC.split())
    for phrase in CORE_PHRASES:
        assert phrase in flat, phrase
    for set_id in ("profile:default", "profile:concise"):
        assert bodies[set_id][0].startswith(f"{BASIC}\n\n"), set_id


# -- deleted or unknown active set (ADR 131 7a, 7c) ------------------------------------


def test_deleted_custom_active_before_the_upgrade_gets_default(pg: tuple[Any, str]) -> None:
    """The active custom set was deleted before the upgrade: 0.15 fell back to Default
    with the core rules, so 0016 activates Default as xomtra:upgrade (R319-1), not a
    state without rules and not any other profile."""
    connect, db = pg
    run(connect, db, PROFILES_STEP)
    seed_custom(connect, "custom:old", "Old.", deleted=True)
    seed_custom(connect, "custom:other", "Other.")
    q(connect, "INSERT INTO guidance.active_change (set_id) VALUES ('custom:old')")
    run(connect, db)
    assert [r[:2] for r in q(connect, PROFILE)] == [("profile:default", "Default")]
    assert q(
        connect,
        "SELECT set_id, changed_by FROM guidance.active_change ORDER BY id DESC LIMIT 1",
    ) == [("profile:default", "xomtra:upgrade")]


def test_live_custom_active_before_the_upgrade_stays(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db, PROFILES_STEP)
    seed_custom(connect, "custom:live", "Live.")
    q(connect, "INSERT INTO guidance.active_change (set_id) VALUES ('custom:live')")
    run(connect, db)
    assert q(connect, PROFILE)[0][0] == "custom:live"


@pytest.mark.parametrize("set_id", ["factory:default", "custom:nope", "profile:Default", ""])
def test_unknown_active_id_after_the_upgrade_gives_nothing(
    pg: tuple[Any, str], set_id: str
) -> None:
    """After 0016 a factory id (or any id without a live row) the admin role appends is
    no way back to text from the code and no way to another profile."""
    connect, db = pg
    run(connect, db)
    q(connect, "INSERT INTO guidance.active_change (set_id) VALUES (%s)", (set_id,), GUI)
    assert q(connect, PROFILE, role=MCP) == []
    # The old function of 0.15 no longer resolves factory ids into text either.
    old = q(connect, "SELECT set_id, name, body FROM guidance.active_set()", role=MCP)
    if set_id.startswith("factory:"):
        assert old == [(set_id, None, None)]  # an id only, no text
    else:
        assert old == []
