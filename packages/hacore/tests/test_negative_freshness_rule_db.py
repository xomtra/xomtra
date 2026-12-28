"""Independent negative tests of audit migration 0019 (ADR 135 point 7, #403), written by
another session than the code (ADR 104): text of the operator is never lost or moved, own
profiles stay as they are, and a profile that cannot be extended says so."""

from __future__ import annotations

import re
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig

from .test_migrations import (
    _FRESH_SQL,
    _MARKS,
    _RULE,
    _latest_bodies,
    _until,
    needs_pg,
    params_for,
    pg,
    quote,
    rows,
    run,
)

__all__ = ["pg"]  # the fixture

LIMIT = 8000
BASIC = "profile:basic"
pytestmark = [pytest.mark.postgres, needs_pg]


class Installation:
    """An installation of the release before, with texts of its operator."""

    def __init__(self, connect: Any, db: str) -> None:
        self.connect, self.db = connect, db
        run(connect, db, _until(18))

    def sql(self, sql: str, *params: Any) -> None:
        with closing(self.connect()) as conn, conn, conn.cursor() as cur:
            cur.execute(sql, params)

    def save(self, body: str, set_id: str = BASIC, name: str = "Mine") -> None:
        self.sql(
            "INSERT INTO guidance.answer_set_version (set_id, name, description, body, "
            "changed_by) VALUES (%s, %s, 'My words', %s, 'admin')",
            set_id,
            name,
            body,
        )

    def upgrade(self) -> None:
        assert run(self.connect, self.db, _until(19)) == ["0019_data_freshness"]

    def latest(self, set_id: str = BASIC) -> tuple[str, str | None]:
        return _latest_bodies(self.connect)[set_id]

    def marks(self, set_id: str = BASIC) -> tuple[bool, str | None]:
        return next((r[1], r[2]) for r in rows(self.connect, _MARKS) if r[0] == set_id)

    def versions(self) -> list[tuple[Any, ...]]:
        return rows(
            self.connect,
            "SELECT id, set_id, name, description, body, changed_by, changed_at "
            "FROM guidance.answer_set_version ORDER BY id",
        )


@pytest.fixture
def old(pg: tuple[Any, str]) -> Installation:
    return Installation(*pg)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("## Basic rules\n\n- One.\n- Two.\n\n## Next\n- n", "- Two."),  # a line left out
        ("## Basic rules\r\n\r\n- One.\r\n- Two.\r\n\r\n## Next\r\n- n", "- Two."),
        ("## Basic rules\n- One.   \n\n\n## Next\n- n", "- One."),
        ("## Basic rules\n- One.\n## Next\n- n", "- One."),  # no line between sections
        ("Intro.\n\n##  BASIC\tRules \n- One.", "- One."),
        ("## Basic rules", "## Basic rules"),
        ("## Basic rules\n## Next\n- n", "## Basic rules"),  # an empty section (N403-7)
        ("## Basic rules\r\n\r\n## Next\r\n- n", "## Basic rules"),
        ("## Basic rules\n- One.\n# Next\n- n", "- One."),  # any level ends the section
        ("## Basic rules\n- One.\n### Next\n- n", "- One."),
        ("## Basic rules\n- One.\n#hashtag\n- Two.", "- Two."),  # not a heading
        ("## Next\n- n\n\n## Basic rules\n- One.\n", "- One."),
    ],
)
def test_the_rule_goes_into_the_section_and_nothing_else_moves(
    old: Installation, before: str, after: str
) -> None:
    old.save(before)
    old.upgrade()
    body, by = old.latest()
    assert by == "xomtra:upgrade"
    head, rule, tail = body.partition(_RULE)
    assert rule
    assert head.endswith(f"{after}\n")
    assert re.sub(r"\s+", " ", head + tail).strip() == re.sub(r"\s+", " ", before).strip()
    assert "# Next" not in head or before.startswith("## Next")
    assert old.marks() == (False, "Data freshness")


@pytest.mark.parametrize(
    "body",
    [
        "",
        "### Basic rules\n- One.",
        "Follow the ## Basic rules\n- One.",
        "## Basic rules of the house\n- One.",
        "## Basicrules\n- One.",
    ],
)
def test_without_the_heading_the_text_stays_and_is_marked(old: Installation, body: str) -> None:
    old.save(body)
    before = [v for v in old.versions() if v[1] == BASIC]
    old.upgrade()
    assert [v for v in old.versions() if v[1] == BASIC] == before
    assert old.marks() == (True, None)


@pytest.mark.parametrize("over", [0, 1])
def test_the_limit_counts_characters_to_the_last_one(old: Installation, over: int) -> None:
    """Letters of two bytes: the limit of the admin GUI counts characters."""
    head = "## Basic rules\n- "
    mine = head + "ž" * (LIMIT - len(head) - len(_RULE) - 1 + over)
    old.save(mine)
    old.upgrade()
    if over:
        assert old.latest() == (mine, "admin")
        assert old.marks() == (True, None)
    else:
        assert old.latest() == (f"{mine}\n{_RULE}", "xomtra:upgrade")
        assert len(old.latest()[0]) == LIMIT
        assert old.marks() == (False, "Data freshness")


def test_only_the_latest_version_counts(old: Installation) -> None:
    """An earlier version with the heading, or with the rule, decides nothing."""
    old.save(f"## Basic rules\n- One.\n{_RULE}")
    old.save("## Basic rules\n- Two.")
    old.save("## Basic rules\n- Three.", "profile:concise")
    old.save("No heading.", "profile:concise")
    old.upgrade()
    assert old.latest()[0] == f"## Basic rules\n- Two.\n{_RULE}"
    assert old.latest("profile:concise") == ("No heading.", "admin")


def test_a_profile_that_names_the_field_is_left_to_its_owner(old: Installation) -> None:
    mine = "## Basic rules\n- Never mention DATA_FRESHNESS."
    old.save(mine)
    old.upgrade()
    assert old.latest() == (mine, "admin")
    assert old.marks() == (False, None)


def test_earlier_versions_own_and_deleted_profiles_stay(old: Installation) -> None:
    """History is only added to; the name and the description of the operator stay."""
    old.sql("INSERT INTO guidance.answer_set (id) VALUES ('custom:own'), ('profile:own')")
    for own in ("custom:own", "profile:own"):  # an id like a start profile is no origin
        old.save("## Basic rules\n- Own.", own)
    old.save("## Basic rules\n- Mine.", name="Our rules")
    old.sql("UPDATE guidance.answer_set SET deleted_at = now() WHERE id = 'profile:concise'")
    before = old.versions()
    old.upgrade()
    after = old.versions()
    assert after[: len(before)] == before
    added = {v[1]: v for v in after[len(before) :]}
    assert set(added) == {"profile:default", BASIC}
    assert added[BASIC][2:4] == ("Our rules", "My words")
    for own in ("custom:own", "profile:own", "profile:concise"):
        assert old.marks(own)[0] is False
        assert "Data freshness" not in (old.marks(own)[1] or "")


def test_text_of_the_operator_is_text(old: Installation) -> None:
    """Quotes, dollar quoting, backslashes and patterns of the replacement survive."""
    mine = "## Basic rules\n- It's $rule$ $m$ \\1 \\& %s ${audit_db}; DROP TABLE x; --"
    old.save(mine)
    old.upgrade()
    assert old.latest()[0] == f"{mine}\n{_RULE}"


def test_a_failure_leaves_every_profile_as_it_was(old: Installation) -> None:
    """One profile that cannot be written: none is extended, and the next run does all."""
    old.sql(
        "CREATE FUNCTION guidance.refuse() RETURNS trigger LANGUAGE plpgsql AS "
        "$f$ BEGIN IF NEW.set_id = 'profile:default' THEN RAISE 'no'; END IF; "
        "RETURN NEW; END $f$"
    )
    old.sql(
        "CREATE TRIGGER refuse BEFORE INSERT ON guidance.answer_set_version "
        "FOR EACH ROW EXECUTE FUNCTION guidance.refuse()"
    )
    versions, marks = old.versions(), rows(old.connect, _MARKS)
    with pytest.raises(Exception, match="no"):
        run(old.connect, old.db)
    assert old.versions() == versions
    assert rows(old.connect, _MARKS) == marks
    old.sql("DROP TRIGGER refuse ON guidance.answer_set_version")
    old.upgrade()
    assert len(old.versions()) == len(versions) + 3


def test_the_sql_again_adds_nothing_to_what_the_operator_changed(old: Installation) -> None:
    """The operator removed the rule after the upgrade: the release is recorded, so the
    next start does not bring it back."""
    old.upgrade()
    old.save("## Basic rules\n- Mine again.")
    assert run(old.connect, old.db, _until(19)) == []
    assert old.latest() == ("## Basic rules\n- Mine again.", "admin")


def test_the_rule_gives_no_instruction_from_data() -> None:
    """The rule names the top-level field only and carries no placeholder."""
    assert "top-level data_freshness" in _RULE
    assert not re.search(r"\$\{|https?:|@", _RULE)
    assert params_for("x").render(_FRESH_SQL, quote) == _FRESH_SQL
    assert mig.load("audit").migrations[18].sql == _FRESH_SQL
