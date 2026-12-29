"""The test run of E-HA, with the synthetic home in the place of the real copy. Nothing is paid."""

import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from hacore.lake import LakeSettings
from spike.evaluation import home, home_questions, real, real_run
from spike.evaluation.budget import NANO, Ledger
from spike.evaluation.harness import Request, Response, RunInvalid, branches
from spike.evaluation.questions import COUNTED, Question, fingerprints
from spike.evaluation.runner import Setup, run
from spike.evaluation.tests.test_runner import PRICE, Oracle
from spike.evaluation.tests.test_trial import FROZEN
from xomtra_mcp.data import VIEWS

SETTINGS = LakeSettings(
    pg_host="h", pg_db="d", pg_user="u", pg_password="p", local_data_path="/data"
)
type Command = Callable[..., int]
CONSENT: dict[str, Any] = {
    "source": "E-HA",
    "installation": True,
    "provider": "Anthropic",
    "model": FROZEN.model.id,
    "retention": "as read on the page of the provider",
    "categories": ["names and values of sensors"],
    "given": "2026-12-28",
}


@pytest.fixture(autouse=True)
def on_a_computer(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Of an owner whose files are for them alone; these tests run in a CI."""
    for name in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    before = os.umask(0o077)
    yield
    os.umask(before)


def whole() -> list[Question]:
    """35 questions of the form the owner writes, made of the 14 development questions."""
    made: list[Question] = []
    for question in home_questions.home_questions():
        for n in range(3 if question.type in COUNTED else 1):
            if sum(q.type == question.type for q in made) < 5:
                new = {"id": f"{question.id}-{n}", "cluster": f"{question.id}-{n}"}
                text = f"{question.text}{' ' * n}"
                made.append(question.model_copy(update={**new, "text": text}))
    return made


@pytest.fixture(scope="module")
def made(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("copy") / "home.duckdb"
    with home.lake(home.household()) as con:
        real_run.copy(con, path)
    path.chmod(0o600)
    return path


class Fake(Oracle):
    async def __aenter__(self) -> "Fake":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


@pytest.fixture
def start(tmp_path: Path, made: Path, monkeypatch: pytest.MonkeyPatch) -> Command:
    questions = whole()
    files = {name: tmp_path / name for name in ("questions", "salt", "consent", "key", "folder")}
    files["snapshot"] = made
    files["questions"].write_text(json.dumps([q.model_dump(mode="json") for q in questions]))
    salt = bytes(range(32))
    files["salt"].write_text(salt.hex())
    files["consent"].write_text(json.dumps(CONSENT))
    published = tmp_path / "published.json"
    published.write_text(json.dumps({"E-HA": fingerprints(questions, salt)}))
    monkeypatch.setattr(real_run, "PUBLISHED", published)
    monkeypatch.setattr(real_run, "load", lambda: FROZEN)
    monkeypatch.setattr(real_run, "commit", lambda: "0" * 40)
    monkeypatch.setattr(real_run, "read_key", lambda _: "a key")
    monkeypatch.setattr(real_run, "Haiku", lambda _: Fake(questions))

    def command(*words: str, name: str = "run") -> int:
        names = ["questions", "snapshot", "salt"]
        if name == "run":
            names += ["consent", "key", "folder"]
            words = ("--seed", "7", *words)
        given = [word for n in names for word in (f"--{n}", str(files[n]))]
        return real_run.main([name, *given, *words])

    return command


def refused(start: Command, capsys: pytest.CaptureFixture[str], why: str) -> str:
    assert start("--pay") == 2
    error = capsys.readouterr().err
    assert why in error
    return error


def test_a_paid_run(start: Command, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert start("--pay") == 0
    shown = json.loads(capsys.readouterr().out)
    asked = len(whole()) * 2
    assert (shown["planned"], shown["answered"], shown["phase"]) == (asked, asked, "later")
    assert shown["results"]["signal"] == "e_ha_a2_minus_a0"
    # Both branches are right: no difference is a signal, never a passed threshold.
    assert shown["results"]["signalled"] is True
    assert "passed" not in shown["results"]
    text = json.dumps(shown)
    assert not any(q.id in text or q.text in text for q in whole())
    folder = tmp_path / "folder"
    record = json.loads((folder / "record.json").read_text())
    assert record["consent"] == CONSENT
    assert set(record["fingerprints"])
    assert record["valid"]
    assert len((folder / "answers.jsonl").read_text().splitlines()) == asked
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    for name in ("record.json", "answers.jsonl", "log.txt"):
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600
    assert start("--pay") == 2  # never over an earlier run


def test_no_signal_when_the_findings_help(
    start: Command, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(real_run, "Haiku", lambda _: Fake(whole(), {"A0": '{"number": -1}'}))
    assert start("--pay") == 0
    assert json.loads(capsys.readouterr().out)["results"]["signalled"] is False


def test_a_change_of_the_copy_makes_it_invalid(
    start: Command, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    found = iter("abcdefgh")
    monkeypatch.setattr(real, "digest", lambda _: next(found))
    assert start("--pay") == 1
    shown = json.loads(capsys.readouterr().out)
    assert (shown["valid"], shown["results"]) == (False, {})


def test_a_plan_sends_nothing(
    start: Command, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert start() == 0
    assert "nothing was sent" in capsys.readouterr().out
    assert not (tmp_path / "folder").exists()


@pytest.mark.parametrize(
    "change",
    [
        {"installation": False},
        {"model": "another"},
        {"given": "2999-01-01"},
        {"categories": []},
        {"source": "E-CV"},
        {"note": "secret words"},
    ],
)
def test_no_run_without_the_consent(
    start: Command, tmp_path: Path, capsys: pytest.CaptureFixture[str], change: dict[str, Any]
) -> None:
    (tmp_path / "consent").write_text(json.dumps(CONSENT | change))
    assert "secret words" not in refused(start, capsys, "consent")
    (tmp_path / "consent").unlink()
    assert start() == 2


@pytest.mark.parametrize("command", ["snapshot", "seal", "run"])
def test_not_in_a_ci(
    start: Command,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    monkeypatch.setenv("CI", "true")
    if command == "snapshot":
        assert real_run.main([command, "--out", str(tmp_path / "copy")]) == 2
    else:
        assert start(name=command) == 2
    assert "never used in a CI" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["questions", "salt", "consent", "key", "folder"])
def test_no_file_in_a_git_repository(
    start: Command, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    inside = tmp_path / "clone"
    (inside / ".git").mkdir(parents=True)
    if (tmp_path / name).exists():
        (tmp_path / name).rename(inside / name)
    (tmp_path / name).symlink_to(inside / name)
    refused(start, capsys, "outside of every git repository")


def test_no_settings_of_an_instance(
    start: Command, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XOMTRA_SOMETHING", "secret words")
    assert "secret words" not in refused(start, capsys, "XOMTRA_")


def test_another_set_than_published(
    start: Command, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changed = [q.model_dump(mode="json") for q in whole()]
    changed[0]["text"] += "!"
    (tmp_path / "questions").write_text(json.dumps(changed))
    refused(start, capsys, "not the one whose fingerprint was published")


def test_an_error_says_where_and_not_what(
    start: Command, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changed = [q.model_dump(mode="json") for q in whole()]
    changed[3]["type"] = "secret words"
    (tmp_path / "questions").write_text(json.dumps(changed))
    assert "secret words" not in refused(start, capsys, "3.type")


def test_a_short_history(
    start: Command, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(real, "HISTORY", timedelta(days=5000))
    refused(start, capsys, "days of history")


def test_an_error_of_the_lake_shows_no_password(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def away(*_: object, **__: object) -> None:
        raise duckdb.IOException("password=synthetic-secret")

    monkeypatch.setattr(real_run, "connect", away)
    monkeypatch.setattr("hacore.lake.LakeSettings.from_env", lambda: SETTINGS)
    assert real_run.main(["snapshot", "--out", str(tmp_path / "copy")]) == 2
    assert capsys.readouterr().err == "failed: IOException\n"
    assert not (tmp_path / "copy").exists()


def test_the_copy_is_for_its_owner_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("hacore.lake.LakeSettings.from_env", lambda: SETTINGS)
    monkeypatch.setattr(real_run, "connect", lambda *_, **__: home.lake(home.household()))
    (tmp_path / "clone/.git").mkdir(parents=True)
    assert real_run.main(["snapshot", "--out", str(tmp_path / "clone/copy")]) == 2
    assert "outside of every git repository" in capsys.readouterr().err
    path = tmp_path / "copy"
    spill = replace(SETTINGS, temp_directory=str(tmp_path / "clone/spill"))
    with monkeypatch.context() as patch:
        patch.setattr("hacore.lake.LakeSettings.from_env", lambda: spill)
        assert real_run.main(["snapshot", "--out", str(path)]) == 2
    assert "outside of every git repository" in capsys.readouterr().err
    os.umask(0o022)
    assert real_run.main(["snapshot", "--out", str(path)]) == 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    before = path.read_bytes()
    assert real_run.main(["snapshot", "--out", str(path)]) == 2
    assert path.read_bytes() == before


def test_an_error_during_the_run_shows_its_kind_alone(
    start: Command, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Broken(Fake):
        async def respond(self, request: Request) -> Response:
            raise RuntimeError("secret words")

    monkeypatch.setattr(real_run, "Haiku", lambda _: Broken(whole()))
    assert start("--pay") == 1
    told = capsys.readouterr()
    assert json.loads(told.out)["problem"] == "RuntimeError"
    assert "secret words" not in told.out + told.err


def test_seal(start: Command, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert start(name="seal") == 2  # the salt is there: a second one would not fit the first
    (tmp_path / "salt").unlink()
    capsys.readouterr()
    assert start(name="seal") == 0
    shown = json.loads(capsys.readouterr().out)
    salt = bytes.fromhex((tmp_path / "salt").read_text())
    assert shown == {"E-HA": fingerprints(whole(), salt)}
    assert stat.S_IMODE((tmp_path / "salt").stat().st_mode) == 0o600


def test_an_answer_the_branches_do_not_see(made: Path) -> None:
    first = next(q for q in whole() if q.type == 6)
    cause = first.expected.reply.cause
    assert cause

    def about(entity: str) -> Question:
        reply = first.expected.reply.model_copy(
            update={"cause": cause.model_copy(update={"entity": entity})}
        )
        return first.model_copy(
            update={"expected": first.expected.model_copy(update={"reply": reply})}
        )

    with real.opened(made) as con:
        assert real.unseen(whole(), con) == []
        assert real.unseen([about("person.resident")], con) == [first.id]
        assert real.unseen([about("sensor.is_not_there")], con) == [first.id]


def test_the_copy_is_the_lake(made: Path) -> None:
    """Without the one person, whom no branch sees."""
    with home.lake(home.household()) as lake, real.opened(made) as con:
        for view in VIEWS.values():
            rows = f"SELECT count(*) FROM lake.{view.source}"
            seen = " AND ".join(
                f"{c} IS DISTINCT FROM 'person.resident'" for c in view.entity_columns
            )
            assert con.execute(rows).fetchall() == lake.execute(f"{rows} WHERE {seen}").fetchall()
        with pytest.raises(duckdb.Error):
            con.execute("DELETE FROM lake.silver.states")


def test_no_entity_that_every_branch_hides(tmp_path: Path) -> None:
    assert not any(grant.allow_entities for grant in branches().values())  # else copy needs it
    path = tmp_path / "copy"
    with home.lake(home.household()) as con:
        (found,) = con.execute("SELECT count(*) FROM lake.catalog.finding").fetchall()[0]
        assert found
        con.execute(
            "UPDATE lake.catalog.finding SET related_entity_id = NULL, "
            "entity_group = ['lock.secret', 'light.living'], related_group = NULL"
        )
        con.execute("UPDATE lake.catalog.finding_weekly SET related_entity_id = 'lock.secret'")
        real_run.copy(con, path)
    with real.opened(path) as con:
        for table in real_run.TABLES:  # every column, as the file may hold a text compressed
            hidden = f"FROM lake.{table} AS t WHERE regexp_matches(t::VARCHAR, '(lock|person)\\.')"
            assert con.execute(f"SELECT count(*) {hidden}").fetchall() == [(0,)], table
        rows = con.execute("SELECT DISTINCT entity_group, related_group FROM lake.catalog.finding")
        assert rows.fetchall() == [(["light.living"], None)]
        weekly = con.execute("SELECT count(*) FROM lake.catalog.finding_weekly").fetchall()
        assert weekly == [(0,)]


async def test_only_e_ha_and_both_branches(made: Path, tmp_path: Path) -> None:
    salt = bytes(range(32))
    path = tmp_path / "q.json"
    path.write_text(json.dumps([q.model_dump(mode="json") for q in whole()]))
    consent = real.Consent.model_validate_json(json.dumps(CONSENT))
    given = real.Real(path, made, salt, {"E-HA": fingerprints(whole(), salt)}, consent)
    ledger = Ledger.create(tmp_path / "ledger", FROZEN.budget_usd)
    for source, names, why in (("E-CV", ["A3"], "only for E-HA"), ("E-HA", ["A2"], "both")):
        with pytest.raises(RunInvalid, match=why):
            await run(
                Setup(source, names, "c", 7, real=given), Oracle(whole()), FROZEN, ledger, PRICE
            )
    assert ledger.left("later") == round(FROZEN.budget_usd.reserved_for_later * NANO)
    assert ledger.spent() == 0


def test_only_what_the_server_reads_is_copied(tmp_path: Path) -> None:
    path = tmp_path / "copy"
    with home.lake(home.household()) as con:
        con.execute("CREATE TABLE lake.silver.passwords AS SELECT 'secret words' AS word")
        con.execute("UPDATE lake.silver.states SET attributes = '{\"secret\": 1}'")
        real_run.copy(con, path)
    with real.opened(path) as con:
        found = con.execute(
            "SELECT schema_name || '.' || table_name FROM duckdb_tables() "
            "WHERE database_name = 'lake' ORDER BY ALL"
        ).fetchall()
        # A new one has to be written here, for a review.
        assert [name for (name,) in found] == [
            "catalog.analysis_run",
            "catalog.drift",
            "catalog.entity",
            "catalog.finding",
            "catalog.finding_weekly",
            "silver.entities",
            "silver.states",
            "silver.statistics",
            "silver.statistics_meta",
        ]
        left = con.execute("SELECT count(attributes) FROM lake.silver.states").fetchall()
        assert left == [(0,)]


def test_nothing_else_reads_the_real_data() -> None:
    """A new reader has to be written here, for a review. No workflow is one."""
    root = Path(__file__).parents[3]
    reader = re.compile(r"\breal_run\b|evaluation\.real\b|import .*\breal\b|from \.+real\b")
    files = [*root.glob("spike/**/*.py"), *root.glob("scripts/**/*.py")]
    files += root.glob(".github/**/*.y*ml")
    found = {str(f.relative_to(root)) for f in files if reader.search(f.read_text("utf-8"))}
    assert {name for name in found if "/tests/" not in name} == {
        "spike/evaluation/real.py",
        "spike/evaluation/real_run.py",
        "spike/evaluation/runner.py",
    }
