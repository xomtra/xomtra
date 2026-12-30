"""The copy of real data and the questions of its owner, for the test run of E-HA (ADR 138).

The command is in ``real_run``.
"""

import os
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from fnmatch import fnmatchcase
from hashlib import file_digest
from hmac import compare_digest
from hmac import digest as keyed
from pathlib import Path
from typing import Annotated, Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from hacore.lake import sql_literal
from spike.evaluation.criteria import Criteria
from spike.evaluation.development import Generated
from spike.evaluation.harness import RunInvalid, branches
from spike.evaluation.home import Place, not_installed, scratch, served
from spike.evaluation.questions import CANNOT, Question, check_set, fingerprints
from xomtra_mcp.data import VIEWS, lockdown

SOURCE = "E-HA"
HISTORY = timedelta(days=30)  # annex P of ADR 138
Words = Annotated[str, Field(min_length=1)]


class Consent(BaseModel):
    """The word of the owner that data of this source may go to the provider (ADR 138, part D)."""

    model_config = ConfigDict(
        extra="forbid", hide_input_in_errors=True, strict=True, str_strip_whitespace=True
    )

    source: Literal["E-HA"]
    installation: Literal[True]  # a copy of the installation of the owner may be used
    provider: Literal["Anthropic"]
    model: str
    retention: Words  # how the provider keeps and uses the data on the day of the consent
    categories: Annotated[list[Words], Field(min_length=1)]
    given: date


@dataclass(frozen=True)
class Real:
    """The files of the owner. Nothing of them is ever shown."""

    questions: Path = field(repr=False)
    snapshot: Path = field(repr=False)
    salt: bytes = field(repr=False)
    published: Mapping[str, Any]
    consent: Consent = field(repr=False)


def not_in_a_ci() -> None:
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        raise RunInvalid("real data are never used in a CI")


def private(path: Path) -> bytes:
    """What is in a file nobody else can read. Without waiting for a pipe."""
    with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as file:
        only_owner(os.fstat(file.fileno()))
        return file.read()


def only_owner(found: os.stat_result) -> None:
    if not stat.S_ISREG(found.st_mode) or found.st_mode & 0o077:
        raise RunInvalid("every file of a run must be a plain file with the mode 0600")


def places(error: ValidationError) -> list[str]:
    """Where it is wrong, not what is there: people paste an error to others.

    The name of a field that does not belong there is a text of the owner."""
    found = []
    for e in error.errors():
        known = e["loc"][:-1] if e["type"] == "extra_forbidden" else e["loc"]
        found.append(f"{'.'.join(map(str, known)) or 'the file'} ({e['type']})")
    return found[:5]


def read_questions(path: Path) -> list[Question]:
    try:
        return TypeAdapter(list[Question]).validate_json(private(path))
    except ValidationError as error:
        raise RunInvalid(f"the questions cannot be read: {'; '.join(places(error))}") from None


def read_consent(path: Path) -> Consent:
    try:
        return Consent.model_validate_json(private(path))
    except ValidationError as error:
        raise RunInvalid(f"no valid consent: {'; '.join(places(error))}") from None


def numbered(questions: Sequence[Question]) -> list[Question]:
    """The same set with numbers for its names, so that what is wrong can be shown."""
    ids = [q.id for q in questions]
    clusters = [q.cluster for q in questions]
    return [
        q.model_copy(
            update={
                "id": f"question {ids.index(q.id) + 1}",
                "cluster": f"the cluster of question {clusters.index(q.cluster) + 1}",
            }
        )
        for q in questions
    ]


def sealed(questions: Sequence[Question], salt: bytes, copied: str) -> dict[str, Any]:
    """What ``seal`` shows and a run has to find again: of the set, and of the copy it was
    checked against. The salt keeps others from telling whether a copy they have is this one."""
    return {**fingerprints(questions, salt), "copy": keyed(salt, copied.encode(), "sha256").hex()}


def same_copy(real: Real) -> None:
    published = (real.published.get(SOURCE) or {}).get("copy")
    found = sealed([], real.salt, digest(real.snapshot))["copy"]
    if not isinstance(published, str) or not compare_digest(found, published):
        raise RunInvalid("the copy is not the one that was sealed with the set")


def generated(real: Real, criteria: Criteria) -> Generated:
    """The set, after everything a run over real data needs. The runner comes through here."""
    if criteria.state != "frozen":
        raise RunInvalid("a test run needs frozen criteria")
    if real.consent.model != criteria.model.id or real.consent.given > date.today():
        raise RunInvalid("the consent is for another model or for a day to come")
    not_in_a_ci()
    not_installed()
    found = read_questions(real.questions)
    published = real.published.get(SOURCE) or {}
    if fingerprints(found, real.salt) != {k: v for k, v in published.items() if k != "copy"}:
        raise RunInvalid("the set is not the one whose fingerprint was published")
    same_copy(real)
    if wrong := check_set(numbered(found), criteria, test=True):
        raise RunInvalid("; ".join(wrong))
    return Generated(found, None)


def digest(path: Path) -> str:
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


@contextmanager
def opened(snapshot: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    """The copy, only to read. The files of large queries go to a folder that is deleted."""
    only_owner(snapshot.stat())
    if snapshot.with_name(f"{snapshot.name}.wal").exists():  # DuckDB would read it as well
        raise RunInvalid("the copy has changes in a second file beside it: make a new one")
    with (
        scratch() as folder,
        duckdb.connect(config={"temp_directory": folder}) as con,
    ):
        con.execute("SET TimeZone = 'UTC'")
        try:
            con.execute(f"ATTACH {sql_literal(str(snapshot))} AS lake (READ_ONLY)")
            for view in VIEWS.values():
                con.execute(f"SELECT 1 FROM lake.{view.source} LIMIT 0")  # noqa: S608 (fixed)
        except duckdb.Error as error:
            raise RunInvalid(f"the copy cannot be read: {type(error).__name__}") from None
        first, last = con.execute(
            "SELECT min(period_start), max(period_start) FROM lake.silver.statistics"
        ).fetchall()[0]
        if first is None or last - first < HISTORY:
            raise RunInvalid(f"the copy needs at least {HISTORY.days} days of history")
        yield con


@contextmanager
def place(real: Real, names: Sequence[str]) -> Iterator[Place]:
    not_installed()
    with opened(real.snapshot) as con:
        same_copy(real)  # the opened one, whatever lay there when the set was read
        lockdown(con, [])
        made = served(con, names, data=lambda: digest(real.snapshot))
        yield made


def unseen(questions: Sequence[Question], con: duckdb.DuckDBPyConnection) -> list[str]:
    """The questions whose answer names an entity that the branches do not see (part B)."""
    there = {
        name for (name,) in con.execute("SELECT entity_id FROM lake.silver.entities").fetchall()
    }
    denied = {pattern for grant in branches().values() for pattern in grant.deny_entities}

    def hides(name: str) -> bool:
        return any(fnmatchcase(name, pattern) for pattern in denied)

    wrong = []
    for question in questions:
        reply = question.expected.reply
        named = [*(reply.ids or []), *([reply.cause.entity] if reply.cause else [])]
        # An area or a day is no entity. The copy leaves out what is denied.
        named += [name for name in [reply.category or ""] if name in there or hides(name)]
        entities = [name for name in named if "." in name]
        if question.type not in CANNOT and any(
            name not in there or hides(name) for name in entities
        ):
            wrong.append(question.id)
    return wrong
