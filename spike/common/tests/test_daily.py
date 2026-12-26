"""The daily run: old rows go first and always, and one bad source does not stop the others."""

import ast
import logging
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from spike.common import store
from spike.common.contract import Dataset, Row
from spike.common.source import Pull, SourceError
from spike.common.store import Keep, Stored, Written
from spike.common.tests.test_store import DAY, HOSTS, RUNS, T0, count, host, lake, run
from spike.daily import Job, daily

__all__ = ["lake"]
SECRET = "hunter2-from-the-source"


class Fake:
    """Gives what it is told to, or raises it."""

    def __init__(self, answer: Sequence[Row] | BaseException, unknown: list[str] | None = None):
        self.answer, self.unknown, self.asked = answer, unknown or [], 0

    def pull(self, dataset: Dataset) -> Pull:
        self.asked += 1
        if isinstance(self.answer, BaseException):
            raise self.answer
        return Pull(list(self.answer), self.unknown)


def at(when: datetime) -> Callable[[], datetime]:
    return lambda: when


def test_a_day(lake: duckdb.DuckDBPyConnection) -> None:
    jobs = [Job(Fake([host(1), host(2)], ["colour"]), HOSTS), Job(Fake([run(1)]), RUNS)]
    report = daily(lake, jobs, at(T0))
    assert report.ok
    assert report.written == {"synth.hosts": Written(2, 2, 0, 0), "synth.runs": Written(1, 1, 0, 0)}
    assert report.unknown_columns == {"synth.hosts": ["colour"]}
    report = daily(lake, jobs, at(T0 + 31 * DAY))
    assert report.deleted["bronze.synth__hosts"] == 2
    assert count(lake, HOSTS, "bronze") == 2


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (SourceError("hosts: rows are missing"), "hosts: rows are missing"),
        (RuntimeError(SECRET), "unexpected RuntimeError"),
        (duckdb.ConversionException(SECRET), "unexpected ConversionException"),
    ],
)
def test_a_source_that_fails_stops_nothing_else(
    lake: duckdb.DuckDBPyConnection,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    text: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    store.write(lake, HOSTS, [host(1)], T0)
    now = T0 + 31 * DAY
    report = daily(lake, [Job(Fake(error), HOSTS), Job(Fake([run(1, now)]), RUNS)], at(now))
    assert not report.ok
    assert report.failed == {"synth.hosts": text}
    assert list(report.written) == ["synth.runs"]
    assert report.deleted["bronze.synth__hosts"] == 1
    assert text in caplog.text
    assert SECRET not in caplog.text + repr(report)


def test_rows_that_cannot_be_stored_are_not_quoted(
    lake: duckdb.DuckDBPyConnection, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    report = daily(lake, [Job(Fake([{"id": SECRET, "name": "a"}]), HOSTS)], at(T0))
    assert list(report.failed) == ["synth.hosts"]
    assert SECRET not in caplog.text + repr(report)


def test_old_rows_go_before_the_first_pull(lake: duckdb.DuckDBPyConnection) -> None:
    store.write(lake, HOSTS, [host(1)], T0)
    # The operator stops a pull that hangs: the rows are gone already.
    with pytest.raises(KeyboardInterrupt):
        daily(lake, [Job(Fake(KeyboardInterrupt()), HOSTS)], at(T0 + 31 * DAY))
    assert count(lake, HOSTS, "bronze") == 0


def test_a_deletion_that_fails_is_reported_and_the_pull_goes_on(
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(*_: object, **__: object) -> dict[str, int]:
        raise duckdb.IOException(SECRET)

    monkeypatch.setattr(store, "expire", broken)
    report = daily(lake, [Job(Fake([host(1)]), HOSTS)], at(T0))
    assert not report.ok
    assert report.failed == {"retention": "unexpected IOException"}
    assert report.written["synth.hosts"].new == 1
    assert SECRET not in caplog.text


def test_each_pull_has_the_time_it_began(lake: duckdb.DuckDBPyConnection) -> None:
    times: Iterator[datetime] = iter([T0, T0 + timedelta(hours=1), T0 + timedelta(hours=2)])
    daily(lake, [Job(Fake([host(1)]), HOSTS), Job(Fake([run(1)]), RUNS)], lambda: next(times))
    found = lake.execute("SELECT dataset, _loaded_at FROM lake.bronze._pulls ORDER BY 2").fetchall()
    assert [(name, (when - T0).total_seconds()) for name, when in found] == [
        ("hosts", 3600),
        ("runs", 7200),
    ]


def test_the_agreed_times_reach_the_store(lake: duckdb.DuckDBPyConnection) -> None:
    store.write(lake, HOSTS, [host(1)], T0)
    jobs = [Job(Fake([host(1)]), HOSTS)]
    report = daily(lake, jobs, at(T0 + 3 * DAY), keep=Keep(bronze=2 * DAY))
    assert report.deleted["bronze.synth__hosts"] == 1


@pytest.mark.parametrize("stored", [HOSTS, Stored("synth", HOSTS.dataset)])
def test_a_dataset_that_is_there_twice_starts_nothing(
    lake: duckdb.DuckDBPyConnection, stored: Stored
) -> None:
    fake = Fake([host(1)])
    with pytest.raises(ValueError, match="twice"):
        daily(lake, [Job(fake, HOSTS), Job(fake, stored)], at(T0))
    assert fake.asked == 0


def test_a_clock_without_a_zone_starts_nothing(lake: duckdb.DuckDBPyConnection) -> None:
    fake = Fake([host(1)])
    with pytest.raises(ValueError, match="zone"):
        daily(lake, [Job(fake, HOSTS)], at(T0.replace(tzinfo=None)))
    assert fake.asked == 0


def imported(source: str) -> set[str]:
    """The modules and the names that ``source`` imports, in any form."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {name.name for name in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert not node.level, "nothing here is imported by a relative name"
            found |= {str(node.module)} | {f"{node.module}.{name.name}" for name in node.names}
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)  # for import_module and the like
    return found


@pytest.mark.parametrize(
    "source",
    [
        "import spike.daily as d",
        "from spike import (\n daily)",
        "from spike.daily import daily",
        "import_module('spike.daily')",
    ],
)
def test_every_form_of_the_import_is_seen(source: str) -> None:
    assert "spike.daily" in imported(source)


def test_only_the_rehearsal_starts_the_run() -> None:
    root = Path(__file__).parents[2]
    users = {
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if "tests" not in path.parts and "spike.daily" in imported(path.read_text(encoding="utf-8"))
    }
    assert users == {"rehearsal.py"}


def uses(source: str, name: str) -> bool:
    """``x.name``, an import of it, or its name as a text (``getattr``)."""
    return any(
        (isinstance(node, ast.Attribute) and node.attr == name)
        or (isinstance(node, ast.alias) and node.name == name)
        or (isinstance(node, ast.Constant) and node.value == name)
        for node in ast.walk(ast.parse(source))
    )


@pytest.mark.parametrize(
    "source",
    ["x.connector.pull(d)", "f = x.pull", "getattr(x, 'pull')(d)", "from spike.x import pull"],
)
def test_every_form_of_a_use_is_seen(source: str) -> None:
    assert uses(source, "pull")


def test_only_the_run_takes_and_stores_what_a_pull_gives() -> None:
    """The rows of a pull are of no single moment, and a row that changed may have its older
    values until the next one. A new user has to bear that (``spike/SECURITY.md``) and join
    this list."""
    root = Path(__file__).parents[2]
    code = {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in root.rglob("*.py")
        if "tests" not in path.parts
    }
    assert {name for name, text in code.items() if uses(text, "pull")} == {"daily.py"}
    writers = {
        name
        for name, text in code.items()
        if "store.write(" in text or "spike.common.store.write" in imported(text)
    }
    assert writers == {"daily.py", "evaluation/backups.py"}  # the second makes its rows itself
