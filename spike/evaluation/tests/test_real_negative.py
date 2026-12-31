"""Attacks on the test run of E-HA, written by another session than the code. Nothing is paid.

The home is synthetic. ``MARK`` stands for whatever a real copy, a real question or a consent
holds: it may be in the files of a run, never in what the command shows.
"""

import hashlib
import hmac
import json
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb
import pytest

from hacore.lake import LakeSettings
from spike.evaluation import anthropic_api, home, real, real_run
from spike.evaluation.budget import Ledger
from spike.evaluation.harness import Request, Response, RunInvalid, branches
from spike.evaluation.questions import Question
from spike.evaluation.runner import Setup, run
from spike.evaluation.tests.test_real import CONSENT, Fake, whole
from spike.evaluation.tests.test_runner import PRICE, Oracle
from spike.evaluation.tests.test_trial import FROZEN
from xomtra_mcp.data import KNOWN_VIEWS, VIEWS, DataAccess
from xomtra_mcp.policy import Access

MARK = "bedroom of Nobody Real"
KEY = "sk-ant-" + "api03-" + "A" * 95
SALT = bytes(range(32))
type Dumped = list[dict[str, Any]]
NEEDED = {
    f"XOMTRA_{name}": "x"
    for name in (
        *("LAKE_PG_HOST", "LAKE_PG_DB", "LAKE_PG_USER", "LAKE_PG_PASSWORD"),
        *("S3_ENDPOINT", "S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_BUCKET"),
    )
}
SETTINGS = LakeSettings.from_env(NEEDED)


@pytest.fixture(scope="module")
def made(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("copy") / "home.duckdb"
    with home.lake(home.household()) as con:
        real_run.copy(con, path)
    path.chmod(0o600)
    return path


class Desk:
    """The files of the owner and the command over them."""

    def __init__(self, folder: Path, snapshot: Path, capfd: pytest.CaptureFixture[str]) -> None:
        self.folder, self.capfd = folder, capfd
        self.files = {n: folder / n for n in ("questions", "salt", "consent", "key", "folder")}
        self.files["snapshot"] = snapshot
        self.questions = [q.model_dump(mode="json") for q in whole()]
        self.write("questions", json.dumps(self.questions))
        self.write("salt", SALT.hex())
        self.write("consent", json.dumps(CONSENT))
        self.write("key", KEY)

    def write(self, name: str, text: str) -> None:
        self.files[name].write_text(text)
        self.files[name].chmod(0o600)

    def __call__(self, name: str, *words: str) -> tuple[int, str]:
        """The code and all that a person sees, on both outputs."""
        names = ["questions", "snapshot", "salt"]
        if name == "run":
            names += ["consent", "key", "folder"]
            words = ("--seed", "7", *words)
        given = [w for n in names for w in (f"--{n}", str(self.files[n]))]
        if name == "snapshot":
            given = ["--out", str(self.folder / "out.duckdb")]
        code = real_run.main([name, *given, *words])
        shown = self.capfd.readouterr()
        return code, shown.out + shown.err


@pytest.fixture
def desk(
    tmp_path: Path,
    made: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> Desk:
    for name in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    published = tmp_path / "published.json"
    published.write_text(json.dumps({"E-HA": real.sealed(whole(), SALT, real.digest(made))}))
    monkeypatch.setattr(real_run, "PUBLISHED", published)
    monkeypatch.setattr(real_run, "load", lambda: FROZEN)
    monkeypatch.setattr(real_run, "commit", lambda: "0" * 40)
    monkeypatch.setattr(real_run, "Haiku", lambda _: Fake(whole()))
    return Desk(tmp_path, made, capfd)


@pytest.fixture
def unpaid(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What was sent to the model. Fails nothing by itself."""
    sent: list[str] = []

    class Counting(Fake):
        async def respond(self, request: Request) -> Response:
            sent.append("something")
            return await super().respond(request)

    monkeypatch.setattr(real_run, "Haiku", lambda _: Counting(whole()))
    return sent


@contextmanager
def lake_with(statement: str) -> Iterator[duckdb.DuckDBPyConnection]:
    with home.lake(home.household()) as con:
        con.execute(statement)
        yield con


# --- What the command shows


@pytest.mark.parametrize("command", ["seal", "run"])
@pytest.mark.parametrize("where", ["key", "deep key", "value", "text", "not json"])
def test_an_error_in_the_questions_shows_nothing_of_them(
    desk: Desk, command: str, where: str
) -> None:
    changed: Any = desk.questions
    if where == "key":
        changed[0][MARK] = 1
    elif where == "deep key":
        changed[0]["expected"]["reply"][MARK] = 1
    elif where == "value":
        changed[0]["expected"]["reply"] = {"number": MARK}
    elif where == "text":
        changed[0]["source"] = MARK
    text = json.dumps(changed) if where != "not json" else f'[{{"text": "{MARK}" oops'
    desk.write("questions", text)
    desk.files["salt"].unlink() if command == "seal" else None
    code, shown = desk(command)
    assert code == 2
    assert MARK not in shown


@pytest.mark.parametrize("change", [{MARK: 1}, {"provider": MARK}, {"given": MARK}])
def test_an_error_in_the_consent_shows_nothing_of_it(desk: Desk, change: dict[str, Any]) -> None:
    desk.write("consent", json.dumps(CONSENT | change))
    code, shown = desk("run", "--pay")
    assert code == 2
    assert MARK not in shown


def test_the_checks_of_a_set_name_no_client_and_no_entity(desk: Desk) -> None:
    """A cluster is a client, an entity or an event: a name of the home."""
    for question in desk.questions:
        question["cluster"] = MARK
    desk.write("questions", json.dumps(desk.questions))
    desk.files["salt"].unlink()
    code, shown = desk("seal")
    assert code == 2
    assert MARK not in shown


@pytest.mark.parametrize("twice", [True, False])
def test_the_checks_of_a_set_show_no_id(desk: Desk, twice: bool) -> None:
    """The ids "may themselves say something" (``questions.fingerprints``)."""
    if twice:
        desk.questions[0]["id"] = desk.questions[1]["id"] = MARK
    else:
        asked = next(q for q in desk.questions if q["type"] == 6)
        asked["id"] = MARK
        asked["expected"]["reply"]["cause"]["entity"] = "sensor.is_not_there"
    desk.write("questions", json.dumps(desk.questions))
    desk.files["salt"].unlink()
    code, shown = desk("seal")
    assert code == 2
    assert MARK not in shown


def test_a_failed_copy_shows_no_value_of_the_lake(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DuckDB repeats the value it could not read. A table is copied before it fails."""
    broken = (
        "ALTER TABLE lake.silver.states RENAME TO before; "
        "CREATE VIEW lake.silver.states AS SELECT * REPLACE "
        f"(CAST(CAST('{MARK}' || state AS INTEGER) AS VARCHAR) AS state) FROM lake.silver.before"
    )
    monkeypatch.setattr(real_run, "connect", lambda *_, **__: lake_with(broken))
    monkeypatch.setattr(LakeSettings, "from_env", classmethod(lambda *_: SETTINGS))
    code, shown = desk("snapshot")
    assert (code, shown) == (2, "failed: ConversionException\n")
    assert [p.name for p in desk.folder.iterdir() if p.name.startswith("out")] == []


@pytest.mark.parametrize(
    "changes",
    [
        [
            "ALTER TABLE silver.statistics RENAME period_start TO period_starts",
            f'ALTER TABLE silver.statistics RENAME source TO "period_start {MARK}"',
        ],
        [
            "DROP TABLE silver.entities",
            f'CREATE TABLE silver.old AS SELECT 1 AS a, 2 AS "{MARK}"',
            f'CREATE VIEW silver.entities AS SELECT "{MARK}" FROM silver.old',
            f'ALTER TABLE silver.old DROP "{MARK}"',
        ],
    ],
    ids=["column", "view"],
)
def test_a_strange_copy_shows_no_name_of_it(desk: Desk, made: Path, changes: list[str]) -> None:
    other = desk.folder / "strange.duckdb"
    other.write_bytes(made.read_bytes())
    with duckdb.connect(str(other)) as con:
        for change in changes:
            con.execute(change)
    other.chmod(0o600)
    desk.files["snapshot"] = other
    published = {"E-HA": real.sealed(whole(), SALT, real.digest(other))}  # else it stops there
    (desk.folder / "published.json").write_text(json.dumps(published))
    code, shown = desk("run")
    assert code == 2
    assert "the copy cannot be read" in shown or shown == "failed: BinderException\n"
    assert MARK not in shown


class Talking(Fake):
    """A model whose failure repeats the data and the key, as a client library can."""

    async def respond(self, request: Request) -> Response:
        os.write(1, f"{MARK} {KEY}".encode())
        print(MARK, KEY)
        raise ValueError(f"{MARK}: {KEY}")


def test_a_failure_of_the_model_shows_its_kind_alone(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(real_run, "Haiku", lambda _: Talking(whole()))
    code, shown = desk("run", "--pay")
    assert code == 1
    assert json.loads(shown)["problem"] == "ValueError"
    assert MARK not in shown
    assert "sk-ant-" not in shown


@pytest.mark.parametrize(
    "text", [KEY + " " + MARK, KEY + "!", KEY + "\n" + KEY], ids=["words", "sign", "twice"]
)
def test_a_wrong_file_of_the_key_is_not_repeated(desk: Desk, text: str) -> None:
    desk.write("key", text)
    code, shown = desk("run", "--pay")
    assert code == 2
    assert "sk-ant-" not in shown
    assert MARK not in shown


@pytest.mark.parametrize(
    "form",
    [["--key", KEY], [f"--key={KEY}"], [KEY], [f"--x={KEY}"]],
    ids=["apart", "joined", "alone", "unknown"],
)
def test_a_key_as_an_argument_is_not_repeated(desk: Desk, form: list[str]) -> None:
    code, shown = desk("run", *form)
    assert code == 2
    assert KEY not in shown


def test_a_key_in_a_place_of_another_file_is_not_repeated(desk: Desk) -> None:
    """The files are mixed up."""
    for name in ("questions", "salt", "consent"):
        kept = desk.files[name].read_text()
        desk.write(name, KEY)
        code, shown = desk("run")
        assert code == 2
        assert "sk-ant-" not in shown
        desk.write(name, kept)


def test_the_plan_and_the_objects_show_no_question(desk: Desk) -> None:
    code, shown = desk("run")
    assert code == 0
    assert not any(q.text in shown or q.id in shown for q in whole())
    consent = real.Consent.model_validate_json(json.dumps(CONSENT | {"retention": MARK}))
    held = real.Real(Path(MARK), Path(MARK), MARK.encode(), {}, consent)
    assert MARK not in repr(Setup("E-HA", ["A0", "A2"], "c", 7, real=held))


# --- Without the consent, in a CI, with another set


@pytest.mark.parametrize(
    "change",
    [
        {"retention": "  "},
        {"categories": [" "]},
        {"installation": "true"},
        {"given": 0},
        {"provider": "anthropic"},
    ],
)
def test_a_consent_that_says_nothing(desk: Desk, unpaid: list[str], change: dict[str, Any]) -> None:
    desk.write("consent", json.dumps(CONSENT | change))
    assert desk("run", "--pay")[0] == 2
    assert unpaid == []


@pytest.mark.parametrize("field", sorted(CONSENT))
def test_a_consent_with_a_part_left_out(desk: Desk, unpaid: list[str], field: str) -> None:
    desk.write("consent", json.dumps({k: v for k, v in CONSENT.items() if k != field}))
    assert desk("run", "--pay")[0] == 2
    assert unpaid == []
    assert not desk.files["folder"].exists()


@pytest.mark.parametrize("name", ["CI", "GITHUB_ACTIONS"])
@pytest.mark.parametrize("command", ["snapshot", "seal", "run"])
def test_no_command_in_a_ci(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, unpaid: list[str], name: str, command: str
) -> None:
    """Part D: real data never come to a CI. The copy and the seal read them too."""
    opened: list[str] = []

    def connect(*_: Any, **__: Any) -> Any:
        opened.append("lake")
        return lake_with("SELECT 1")

    monkeypatch.setattr(real_run, "connect", connect)
    monkeypatch.setattr(LakeSettings, "from_env", classmethod(lambda *_: SETTINGS))
    monkeypatch.setenv(name, "true")
    if command == "seal":
        desk.files["salt"].unlink()
    assert desk(command)[0] == 2
    assert opened == []
    assert unpaid == []


async def test_the_runner_itself_asks_for_the_consent(made: Path, tmp_path: Path) -> None:
    """Not only the command: ``run`` is what sends the data."""
    path = tmp_path / "q.json"
    path.write_text(json.dumps([q.model_dump(mode="json") for q in whole()]))
    path.chmod(0o600)
    other = real.Consent.model_validate_json(json.dumps(CONSENT | {"model": "another"}))
    given = real.Real(
        path, made, SALT, {"E-HA": real.sealed(whole(), SALT, real.digest(made))}, other
    )
    ledger = Ledger.create(tmp_path / "ledger", FROZEN.budget_usd)
    setup = Setup("E-HA", ["A0", "A2"], "c", 7, real=given)
    with pytest.raises(RunInvalid, match="consent"):
        await run(setup, Oracle(whole()), FROZEN, ledger, PRICE)
    assert ledger.spent() == 0


def _answer(questions: Dumped) -> None:
    questions[0]["expected"]["tolerance"] = 5.0


def _order(questions: Dumped) -> None:
    questions[0]["cluster"] = questions[1]["cluster"]


def _less(questions: Dumped) -> None:
    questions.pop()


@pytest.mark.parametrize("change", [_answer, _order, _less, list.clear])
def test_no_other_set(desk: Desk, unpaid: list[str], change: Callable[[Dumped], None]) -> None:
    change(desk.questions)
    desk.write("questions", json.dumps(desk.questions))
    code, shown = desk("run", "--pay")
    assert (code, unpaid) == (2, [])
    assert "published" in shown


@pytest.mark.parametrize("published", [{}, {"E-CV": 1}, {"E-HA": None}, {"E-HA": {}}])
def test_nothing_published_for_the_source(
    desk: Desk, unpaid: list[str], published: dict[str, Any]
) -> None:
    (desk.folder / "published.json").write_text(json.dumps(published))
    assert desk("run", "--pay")[0] == 2
    assert unpaid == []


@pytest.mark.parametrize("source", ["E-CV", "E-CMDB"])
def test_a_published_set_of_another_source(desk: Desk, unpaid: list[str], source: str) -> None:
    for question in desk.questions:
        question["source"] = source
    desk.write("questions", json.dumps(desk.questions))
    found = [Question.model_validate(q) for q in desk.questions]
    text = json.dumps({"E-HA": real.sealed(found, SALT, real.digest(desk.files["snapshot"]))})
    (desk.folder / "published.json").write_text(text)
    assert desk("run", "--pay")[0] == 2
    assert unpaid == []


# --- The copy and the files


def test_the_run_leaves_the_copy_as_it_was(desk: Desk, made: Path) -> None:
    before = (real.digest(made), made.stat().st_mtime_ns, sorted(made.parent.iterdir()))
    assert desk("run", "--pay")[0] == 0
    assert before == (real.digest(made), made.stat().st_mtime_ns, sorted(made.parent.iterdir()))


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO lake.silver.states SELECT * FROM lake.silver.states LIMIT 1",
        "CREATE TABLE lake.silver.more (a INTEGER)",
        "DROP TABLE lake.silver.states",
        "ATTACH '{path}' AS again",
        "COPY lake.silver.states TO '{path}.csv'",
        "SELECT * FROM read_text('{path}')",
        "SET enable_external_access = true",
    ],
)
def test_nothing_can_be_written_or_read_beside_the_copy(
    made: Path, monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    held: list[duckdb.DuckDBPyConnection] = []
    served = home.served

    def keep(con: duckdb.DuckDBPyConnection, *words: Any, **more: Any) -> home.Place:
        held.append(con)
        return served(con, *words, **more)

    monkeypatch.setattr(real, "served", keep)
    consent = real.Consent.model_validate_json(json.dumps(CONSENT))
    published = {"E-HA": real.sealed([], SALT, real.digest(made))}
    with real.place(real.Real(made, made, SALT, published, consent), ["A0"]):
        before = real.digest(made)
        with pytest.raises(duckdb.Error):
            held[0].execute(statement.format(path=made))
        assert real.digest(made) == before


def test_the_copy_is_for_its_owner_alone_and_spills_beside_no_code(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DuckDB puts what does not fit into the memory into ``.tmp`` of the current folder, which
    is the public repository (see ``home.scratch``)."""
    seen: list[tuple[bool, str]] = []

    @contextmanager
    def connect(settings: LakeSettings, *, read_only: bool = False) -> Iterator[Any]:
        with duckdb.connect(config=settings.duckdb_config()) as bare:
            where = bare.execute("SELECT current_setting('temp_directory')").fetchall()[0][0]
        seen.append((read_only, str(where)))
        with lake_with("SELECT 1") as con:
            yield con

    monkeypatch.setattr(LakeSettings, "from_env", classmethod(lambda *_: SETTINGS))
    monkeypatch.setattr(real_run, "connect", connect)
    before = os.umask(0)
    try:
        assert desk("snapshot")[0] == 0
    finally:
        os.umask(before)
    out = desk.folder / "out.duckdb"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    ((read_only, where),) = seen
    assert read_only
    assert Path(where).is_absolute()


@pytest.mark.parametrize("kind", ["file", "link", "dangling link"])
def test_the_copy_replaces_nothing(desk: Desk, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    out, other = desk.folder / "out.duckdb", desk.folder / "other"
    if kind != "dangling link":
        other.write_text("mine")
    out.symlink_to(other) if "link" in kind else out.write_text("mine")
    monkeypatch.setattr(real_run, "connect", lambda *_, **__: lake_with("SELECT 1"))
    monkeypatch.setattr(LakeSettings, "from_env", classmethod(lambda *_: SETTINGS))
    code, _ = desk("snapshot")
    if kind == "dangling link":
        assert stat.S_IMODE(other.stat().st_mode) == 0o600
    else:
        assert code == 2
        assert out.read_text() == "mine"


def test_the_files_of_a_run_under_an_open_umask(desk: Desk) -> None:
    before = os.umask(0)
    try:
        assert desk("run", "--pay")[0] == 0
    finally:
        os.umask(before)
    folder = desk.files["folder"]
    # The ledger holds prices alone.
    held = [p for p in folder.iterdir() if not p.name.startswith("ledger")]
    found = {p.name: stat.S_IMODE(p.stat().st_mode) for p in held}
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert set(found.values()) == {0o600}, found


@pytest.mark.parametrize("name", ["questions", "salt", "consent", "snapshot"])
def test_a_file_that_others_can_read_is_refused(
    desk: Desk, made: Path, unpaid: list[str], name: str
) -> None:
    """As it is for the key. They hold the home of the owner, or what proves the set."""
    if name == "snapshot":
        desk.files[name] = desk.folder / "copy.duckdb"
        desk.files[name].write_bytes(made.read_bytes())
    desk.files[name].chmod(0o644)
    assert desk("run", "--pay")[0] == 2
    assert unpaid == []


@pytest.mark.parametrize("name", ["questions", "salt", "consent", "key", "folder", "snapshot"])
def test_no_file_in_a_repository(desk: Desk, unpaid: list[str], name: str) -> None:
    clone = desk.folder / "clone"
    (clone / ".git").mkdir(parents=True)
    inside = clone / name
    if name != "folder":
        inside.write_bytes(desk.files[name].read_bytes())
        inside.chmod(0o600)
    link = desk.folder / "link"
    link.symlink_to(clone)
    for n, path in enumerate((inside, link / name)):
        desk.files["folder"] = desk.folder / f"folder-{n}"
        desk.files[name] = path
        code, shown = desk("run", "--pay")
        assert code == 2
        assert "outside of every git repository" in shown
    assert unpaid == []


def test_only_what_the_server_reads_is_in_the_copy(made: Path) -> None:
    """The registries hold more of the home than any view shows, and no tool reads them."""
    with duckdb.connect(str(made), read_only=True) as con:
        found = con.execute("SELECT schema_name || '.' || table_name FROM duckdb_tables()")
        read = {view.source for view in VIEWS.values()} | {"catalog.analysis_run"}
        assert {name for (name,) in found.fetchall()} == read


HIDDEN = ("lock.secret", "person.nobody", "sensor.phone_location")


def test_the_branches_see_in_the_copy_what_they_see_in_the_lake(tmp_path: Path) -> None:
    """What is left out of the copy is only what no branch could read, in every place."""
    path = tmp_path / "copy.duckdb"
    with home.lake(home.household()) as lake:
        for entity in HIDDEN:
            for table, column in (
                ("silver.states", "entity_id"),
                ("silver.statistics", "statistic_id"),
                ("silver.entities", "entity_id"),
                ("catalog.entity", "entity_id"),
            ):
                lake.execute(
                    f"INSERT INTO lake.{table} SELECT * REPLACE (? AS {column}) "
                    f"FROM lake.{table} LIMIT 3",
                    [entity],
                )
        for table in ("finding", "finding_weekly"):
            lake.execute(
                f"UPDATE lake.catalog.{table} SET entity_group = ['{HIDDEN[2]}'], related_group = "
                f"[], explained_by = ['{HIDDEN[0]}', 'light.a', NULL] WHERE rowid % 2 = 0"
            )
        lake.execute("UPDATE lake.catalog.analysis_run SET ungrouped = ?", [list(HIDDEN)])
        real_run.copy(lake, path)
        path.chmod(0o600)
        assert [name for name in HIDDEN if name.encode() in path.read_bytes()] == []
        with real.opened(path) as copy:
            for name, grant in branches().items():
                access = Access(
                    roles=(name,),
                    tools=grant.tools,
                    views=grant.views,
                    deny_entities=tuple(grant.deny_entities),
                    hidden_columns=grant.hide_columns,
                    max_rows=10,
                    known_views=KNOWN_VIEWS,
                )
                with (
                    DataAccess(lake).role_cursor(access) as one,
                    DataAccess(copy).role_cursor(access) as two,
                ):
                    for view in sorted(grant.views):
                        rows = f"SELECT count(*), sum(hash(v::VARCHAR)::HUGEINT) FROM {view} v"
                        found = one.execute(rows).fetchall()
                        assert found[0][0] > 0
                        assert found == two.execute(rows).fetchall(), (name, view)


def test_a_category_that_is_a_hidden_entity_is_seen_by_the_seal(made: Path) -> None:
    """The copy does not hold that entity, so its absence from the copy may not clear it."""
    asked = next(q for q in whole() if q.type == 4)
    reply = asked.expected.reply.model_validate({"category": "person.resident"})
    expected = asked.expected.model_copy(update={"reply": reply})
    with real.opened(made) as con:
        assert real.unseen([asked.model_copy(update={"expected": expected})], con) == [asked.id]


# --- The copy that was sealed (second round)


def test_the_fingerprint_of_the_copy_is_keyed_with_the_salt(desk: Desk) -> None:
    desk.files["salt"].unlink()
    code, shown = desk("seal")
    assert code == 0
    found = hashlib.sha256(desk.files["snapshot"].read_bytes()).hexdigest()
    salt = bytes.fromhex(desk.files["salt"].read_text())
    assert json.loads(shown)["E-HA"]["copy"] == hmac.new(salt, found.encode(), "sha256").hexdigest()
    assert found not in shown


@pytest.mark.parametrize("words", [(), ("--pay",)])
@pytest.mark.parametrize("kind", ["upper", "short", "long", "plain", "letters", "list", "gone"])
def test_a_wrong_fingerprint_of_the_copy_starts_nothing(
    desk: Desk, unpaid: list[str], kind: str, words: tuple[str, ...]
) -> None:
    file = desk.folder / "published.json"
    published = json.loads(file.read_text())
    right = published["E-HA"]["copy"]
    wrong: dict[str, Any] = {
        "upper": right.upper(),
        "short": right[:-1],
        "long": right + "0",
        "plain": real.digest(desk.files["snapshot"]),
        "letters": "č" * 64,
        "list": [right],
    }
    if kind == "gone":
        del published["E-HA"]["copy"]
    else:
        published["E-HA"]["copy"] = wrong[kind]
    file.write_text(json.dumps(published))
    assert desk("run", *words)[0] == 2
    assert unpaid == []
    assert not desk.files["folder"].exists()


def test_a_sealed_copy_still_needs_its_own_set(desk: Desk, unpaid: list[str]) -> None:
    desk.questions[0]["text"] += " "
    desk.write("questions", json.dumps(desk.questions))
    code, shown = desk("run")
    assert (code, unpaid) == (2, [])
    assert "the set is not the one" in shown


@pytest.mark.parametrize("words", [(), ("--pay",)])
@pytest.mark.parametrize("through", ["file", "link"])
def test_a_change_waiting_beside_the_copy_starts_nothing(
    desk: Desk, made: Path, unpaid: list[str], words: tuple[str, ...], through: str
) -> None:
    """DuckDB reads the second file, and the fingerprint of the first one stays right."""
    copied = desk.folder / "own.duckdb"
    shutil.copy(made, copied)
    copied.chmod(0o600)
    with duckdb.connect(str(copied)) as con:
        con.execute("SET checkpoint_threshold = '1TB'")
        con.execute("UPDATE silver.entities SET name = 'another'")
        wal = copied.with_name("own.duckdb.wal")
        kept = wal.read_bytes()
    shutil.copy(made, copied)
    wal.write_bytes(kept)
    assert real.digest(copied) == real.digest(made)
    desk.files["snapshot"] = copied
    if through == "link":
        desk.files["snapshot"] = desk.folder / "link"
        desk.files["snapshot"].symlink_to(copied)
    code, shown = desk("run", *words)
    assert (code, unpaid) == (2, [])
    assert "second file" in shown
    assert not desk.files["folder"].exists()


def test_the_copy_is_compared_again_after_it_was_opened(
    desk: Desk, made: Path, monkeypatch: pytest.MonkeyPatch, unpaid: list[str]
) -> None:
    """Another one takes its place once everything was checked and the folder is there."""
    copied = desk.folder / "own.duckdb"
    shutil.copy(made, copied)
    copied.chmod(0o600)
    desk.files["snapshot"] = copied

    def late(_: Path) -> str:
        with duckdb.connect(str(copied)) as con:
            con.execute("UPDATE silver.entities SET name = 'another'")
        return KEY

    monkeypatch.setattr(real_run, "read_key", late)
    code, shown = desk("run", "--pay")
    assert (code, unpaid) == (2, [])
    assert "sealed" in shown


def test_a_copy_put_there_at_the_last_moment_is_not_read(
    desk: Desk, made: Path, monkeypatch: pytest.MonkeyPatch, unpaid: list[str]
) -> None:
    """After the runner has checked everything too: only the look after the opening is left."""
    copied = desk.folder / "own.duckdb"
    shutil.copy(made, copied)
    copied.chmod(0o600)
    desk.files["snapshot"] = copied
    place = real.place

    def late(*words: Any) -> Any:
        with duckdb.connect(str(copied)) as con:
            con.execute("UPDATE silver.entities SET name = 'another'")
        return place(*words)

    monkeypatch.setattr(real, "place", late)
    code, shown = desk("run", "--pay")
    assert (code, unpaid) == (2, [])
    assert "sealed" in shown


@pytest.mark.parametrize("name", ["CI", "GITHUB_ACTIONS"])
def test_the_runner_itself_refuses_a_ci(
    made: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    for other in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(other, raising=False)
    path = tmp_path / "q.json"
    path.write_text(json.dumps([q.model_dump(mode="json") for q in whole()]))
    path.chmod(0o600)
    published = {"E-HA": real.sealed(whole(), SALT, real.digest(made))}
    consent = real.Consent.model_validate_json(json.dumps(CONSENT))
    given = real.Real(path, made, SALT, published, consent)
    assert real.generated(given, FROZEN).questions
    monkeypatch.setenv(name, "true")
    with pytest.raises(RunInvalid, match="CI"):
        real.generated(given, FROZEN)


# --- No path in an error


@pytest.mark.parametrize("name", ["questions", "snapshot", "salt", "consent", "key"])
@pytest.mark.parametrize("kind", ["missing", "folder", "below a file", "link", "open", "loop"])
def test_no_error_shows_the_path_of_a_file(desk: Desk, name: str, kind: str) -> None:
    wrong = desk.folder / MARK
    if kind == "folder":
        wrong.mkdir(mode=0o700)
    elif kind == "below a file":
        wrong.write_text("")
        wrong /= "below"
    elif kind == "link":
        wrong.symlink_to(desk.folder / f"{MARK}2")
    elif kind == "open":
        wrong.write_text("")
        wrong.chmod(0o644)
    elif kind == "loop":
        wrong.symlink_to(wrong)
    desk.files[name] = wrong
    code, shown = desk("run", "--pay")
    assert code == 2
    assert MARK not in shown
    assert str(desk.folder) not in shown


@pytest.mark.parametrize("extra", [[f"/home/{MARK}/questions.json"], [f"--folder2=/x/{MARK}"]])
def test_a_path_in_the_wrong_place_is_not_repeated(desk: Desk, extra: list[str]) -> None:
    """Such as one with a space and without quotes: argparse repeats what it does not know."""
    with pytest.raises(SystemExit) as stopped:
        desk("run", *extra)
    assert stopped.value.code == 2
    shown = desk.capfd.readouterr()
    assert MARK not in shown.out + shown.err


def test_a_path_as_the_seed_is_not_repeated(desk: Desk) -> None:
    with pytest.raises(SystemExit):
        desk("run", "--seed", f"/home/{MARK}")
    shown = desk.capfd.readouterr()
    assert MARK not in shown.out + shown.err


@pytest.mark.parametrize("there", [True, False])
def test_no_path_of_the_new_copy(desk: Desk, monkeypatch: pytest.MonkeyPatch, there: bool) -> None:
    out = desk.folder / MARK / "copy"
    if there:
        out.parent.mkdir()
        out.write_text("")
    monkeypatch.setenv("XOMTRA_LAKE_DATA_PATH", str(desk.folder / MARK / "lake"))
    assert real_run.main(["snapshot", "--out", str(out)]) == 2
    shown = desk.capfd.readouterr()
    assert MARK not in shown.out + shown.err


def test_a_wrong_setting_of_the_instance_is_not_repeated(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such as the password in the line of the port."""
    for name, value in (NEEDED | {"XOMTRA_LAKE_PG_PORT": MARK}).items():
        monkeypatch.setenv(name, value)
    code, shown = desk("snapshot")
    assert code == 2
    assert MARK not in shown


# --- What a refused run leaves behind


@pytest.mark.parametrize("kind", ["missing", "open", "no key", "folder"])
def test_a_wrong_key_leaves_no_folder(desk: Desk, kind: str) -> None:
    """Else the second try is refused as well, for the folder of the first."""
    if kind == "missing":
        desk.files["key"].unlink()
    elif kind == "open":
        desk.files["key"].chmod(0o644)
    elif kind == "no key":
        desk.write("key", "not a key")
    else:
        desk.files["key"] = desk.folder
    assert desk("run", "--pay")[0] == 2
    assert not desk.files["folder"].exists()


@pytest.mark.parametrize("words", [(), ("--pay",)])
@pytest.mark.parametrize("kind", ["setting", "consent", "set", "ci"])
def test_a_refusal_leaves_no_folder_and_sends_nothing(
    desk: Desk,
    monkeypatch: pytest.MonkeyPatch,
    unpaid: list[str],
    kind: str,
    words: tuple[str, ...],
) -> None:
    if kind == "setting":
        monkeypatch.setenv("xomtra_Lake_Pg_Password", MARK)
    elif kind == "consent":
        desk.write("consent", json.dumps(CONSENT | {"model": "another"}))
    elif kind == "set":
        desk.write("questions", json.dumps(desk.questions[1:]))
    else:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    code, shown = desk("run", *words)
    assert (code, unpaid) == (2, [])
    assert MARK not in shown
    assert not desk.files["folder"].exists()


# --- The copy is made in the container of the server


@pytest.mark.parametrize("words", [(), ("--pay",)])
def test_without_the_client_of_the_api_nothing_is_paid(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, words: tuple[str, ...]
) -> None:
    """The image of the server has none. The plan needs none either."""
    monkeypatch.setattr(anthropic_api, "anthropic", None)
    monkeypatch.setattr(real_run, "Haiku", anthropic_api.Haiku)
    code, shown = desk("run", *words)
    assert code == (2 if words else 0), shown
    assert "nothing was sent" in shown or shown.startswith(("failed: ", "refused: "))
    assert KEY not in shown
    assert not desk.files["folder"].exists()


@pytest.mark.parametrize("port", ["1", MARK])
def test_a_password_of_the_service_is_not_shown(tmp_path: Path, port: str) -> None:
    """From its file to the catalog: nobody answers there, or a setting is wrong."""
    secret = tmp_path / "mcp.env"
    settings = NEEDED | {
        "XOMTRA_LAKE_PG_HOST": "127.0.0.1",
        "XOMTRA_LAKE_PG_PORT": port,
        "XOMTRA_LAKE_PG_PASSWORD": "made-up-password",
        "XOMTRA_S3_SECRET_KEY": "made-up-secret",
    }
    secret.write_text("".join(f"{name}={value}\n" for name, value in settings.items()))
    (tmp_path / "out").mkdir()
    done = subprocess.run(  # noqa: S603 (fixed words)
        [
            *(sys.executable, "-m", "spike.evaluation.real_run"),
            *("snapshot", "--out", str(tmp_path / "out/copy")),
        ],
        cwd=Path(__file__).parents[3],
        env={
            **{n: v for n, v in os.environ.items() if n in ("PATH", "PYTHONPATH", "HOME")},
            "XOMTRA_SECRETS_FILE": str(secret),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 2
    assert done.stdout == ""
    assert done.stderr.startswith("refused: " if port == MARK else "failed: ")
    for hidden in ("made-up", MARK, str(tmp_path)):
        assert hidden not in done.stderr
    assert list((tmp_path / "out").iterdir()) == []
