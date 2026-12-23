"""Independent negative tests of the command of the pilot (#410): by another session.

The API is a fake one in this process. The key is made up, and a connection is an error.
"""

import errno
import json
import os
import socket
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

import httpx2
import pytest

from spike.evaluation import pilot
from spike.evaluation.anthropic_api import Haiku
from spike.evaluation.budget import NANO, BudgetExceeded, Ledger
from spike.evaluation.criteria import load
from spike.evaluation.harness import Request, Response, RunInvalid
from spike.evaluation.tests.test_anthropic_api import Api, message
from spike.evaluation.tests.test_pilot import CLEAN, KEY, Command, Fake, start  # noqa: F401
from spike.evaluation.tests.test_runner import Oracle

BUDGET = load().budget_usd
FILES = ["ledger", "mark", "key", "record"]


@pytest.fixture(autouse=True)
def no_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    def connect(*_: object) -> None:
        raise AssertionError("a connection")

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)


@pytest.fixture
def ledger(start: Command, tmp_path: Path) -> Callable[[], Ledger]:  # noqa: F811
    assert start("create") == 0
    return lambda: Ledger(tmp_path / "a/ledger", BUDGET, tmp_path / "b/mark")


def everything(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def real(monkeypatch: pytest.MonkeyPatch, api: Callable[[httpx2.Request], httpx2.Response]) -> None:
    """The real client with an API in this process."""
    transport = httpx2.MockTransport(api)
    monkeypatch.setattr(pilot, "Haiku", partial(Haiku, transport=transport))


def git(folder: Path, *words: str) -> str:
    name = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
    done = subprocess.run(  # noqa: S603
        ["git", *name, *words],  # noqa: S607
        cwd=folder,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "repo"
    (folder / "spike").mkdir(parents=True)
    (folder / "spike/a.py").write_text("a = 1\n")
    git(folder, "init")
    git(folder, "add", ".")
    git(folder, "commit", "-m", "first")
    monkeypatch.setattr(pilot, "ROOT", folder)
    return folder


# Without --pay


def test_without_pay_the_real_client_asks_and_books_nothing(
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    api = Api()
    real(monkeypatch, api)
    ledger().reserve("pilot", 7)
    before = everything(tmp_path)
    assert start("run", "--branch=A0", "--branch=A2", "--branch=A3") == 0
    assert api.requests == []  # also no count of the prompt
    assert KEY not in "".join(capfd.readouterr())
    assert everything(tmp_path) == before


# The key


def test_the_key_is_in_the_header_and_nowhere_else(
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    api = Api(*[message() for _ in range(99)])
    real(monkeypatch, api)
    started: list[Any] = []
    process = subprocess.run

    def seen(*words: Any, **more: Any) -> Any:
        started.append((words, more, dict(os.environ)))
        return process(*words, **more)

    monkeypatch.setattr(pilot, "commit", CLEAN)
    monkeypatch.setattr(subprocess, "run", seen)
    monkeypatch.setattr(pilot, "ROOT", tmp_path / "repo")
    (tmp_path / "repo").mkdir()
    git(tmp_path / "repo", "init")
    git(tmp_path / "repo", "commit", "--allow-empty", "-m", "first")
    assert start("run", "--branch=A2", "--pay") == 0
    assert ledger().spent() > 0
    assert {r.headers["authorization"] for r in api.requests} == {f"Bearer {KEY}"}
    assert all(KEY.encode() not in r.content and KEY not in str(r.url) for r in api.requests)
    assert started
    assert KEY not in repr(started)
    assert KEY not in "".join(capfd.readouterr())
    files = everything(tmp_path)
    assert [name for name, content in files.items() if KEY.encode() in content] == ["key"]


@pytest.mark.parametrize("status", [302, 400, 401, 403, 429, 500])
def test_an_api_that_repeats_the_key(  # noqa: PLR0917
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    status: int,
) -> None:
    def api(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 1000})
        error = {"type": KEY, "message": f"{KEY} is no key"}
        headers = {"request-id": KEY, "location": f"https://elsewhere.example/{KEY}"}
        return httpx2.Response(status, json={"type": "error", "error": error}, headers=headers)

    real(monkeypatch, api)
    start("run", "--branch=A2", "--pay")
    assert ledger().spent() > 0  # the request without an answer counts
    assert KEY not in "".join(capfd.readouterr())
    assert KEY not in (tmp_path / "record").read_text()


@pytest.mark.parametrize("pay", [[], ["--pay"]])
@pytest.mark.parametrize(
    "content",
    [
        "",
        "secret-text",
        KEY.replace("api03", "admin01"),
        KEY.replace("api03", "oat01"),
        KEY + "\nx",
    ],
)
def test_a_file_without_a_key_of_a_workspace(  # noqa: PLR0917
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    content: str,
    pay: list[str],
) -> None:
    (tmp_path / "key").write_text(content)
    assert start("run", "--branch=A0", *pay) == 2
    said = "".join(capfd.readouterr())
    assert not content or content.splitlines()[0] not in said
    assert (Fake.keys, ledger().spent()) == ([], 0)
    assert not (tmp_path / "record").exists()


# Nothing of a run in the public repository


def ways(repo: Path, tmp_path: Path) -> dict[str, str]:
    """Paths that look as if they were elsewhere and end in the repository."""
    (tmp_path / "folder").symlink_to(repo / "spike")
    (tmp_path / "again").symlink_to(tmp_path / "folder")
    (tmp_path / "file").symlink_to(repo / "of-a-run")
    return {
        "plain": f"{repo}/of-a-run",
        "dots": f"{tmp_path}/a/../repo/of-a-run",
        "relative": "of-a-run",
        "relative dots": "../spike/of-a-run",
        "home": "~/of-a-run",
        "link to a folder": f"{tmp_path}/folder/of-a-run",
        "link to a link": f"{tmp_path}/again/of-a-run",
        "link to no file": f"{tmp_path}/file",
        "git": f"{repo}/.git/of-a-run",
        "ignored": f"{repo}/data/of-a-run",
        "the folder": str(repo),
    }


WAYS = ["plain", "dots", "relative", "relative dots", "home", "link to a folder"]
WAYS += ["link to a link", "link to no file", "git", "ignored", "the folder"]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("name", FILES)
def test_every_way_into_the_repository_is_refused(  # noqa: PLR0917
    start: Command,  # noqa: F811
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    way: str,
) -> None:
    assert start("create") == 0
    (repo / "data").mkdir()
    given = ways(repo, tmp_path)[way]
    monkeypatch.setenv("HOME", str(repo))
    monkeypatch.chdir(repo / "spike" if way.startswith("relative") else tmp_path)
    before = everything(repo)
    assert start("run", "--branch=A0", "--pay", **{name: given}) == 2
    if name in {"ledger", "mark"}:
        fresh = {"ledger": tmp_path / "a/new", "mark": tmp_path / "b/new"} | {name: given}
        assert start("create", **fresh) == 2
        assert not (tmp_path / "a/new").exists()
    assert (Fake.keys, Fake.sent) == ([], [])
    assert everything(repo) == before


@pytest.mark.parametrize("pay", [[], ["--pay"]])
def test_a_key_that_works_is_refused_in_the_repository(
    start: Command,  # noqa: F811
    repo: Path,
    pay: list[str],
) -> None:
    """The file is there and would be read."""
    assert start("create") == 0
    key = repo / ".git/key"
    key.write_text(KEY)
    key.chmod(0o600)
    assert start("run", "--branch=A0", *pay, key=key) == 2
    assert (Fake.keys, Fake.sent) == ([], [])


def test_the_repository_is_the_one_of_this_code() -> None:
    assert Path(pilot.__file__).resolve() == pilot.ROOT / "spike/evaluation/pilot.py"


def test_a_folder_with_a_similar_name_is_outside(repo: Path) -> None:
    beside = repo.with_name("repo-files")
    assert pilot.outside(beside / "x") == beside / "x"
    assert pilot.outside(repo / "../x") == repo.parent / "x"


@pytest.mark.parametrize("way", ["{0}/c/mark", "{0}/a/../a/mark"])
def test_the_mark_beside_the_ledger_by_another_name(
    start: Command,  # noqa: F811
    tmp_path: Path,
    way: str,
) -> None:
    (tmp_path / "c").symlink_to(tmp_path / "a")
    assert start("create", mark=way.format(tmp_path)) == 2
    assert list((tmp_path / "a").iterdir()) == []


# A changed repository


@pytest.mark.parametrize("change", ["changed", "staged", "deleted", "new", "new folder", "renamed"])
def test_a_changed_repository_stops_before_the_key_is_read(  # noqa: PLR0917
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    file = repo / "spike/a.py"
    if change in {"changed", "staged"}:
        file.write_text("a = 2\n")
    if change == "staged":
        git(repo, "add", ".")
    if change == "deleted":
        file.unlink()
    if change == "new":
        (repo / "spike/b.py").touch()
    if change == "new folder":
        (repo / "new").mkdir()
        (repo / "new/b.py").touch()
    if change == "renamed":
        git(repo, "mv", "spike/a.py", "spike/b.py")
    monkeypatch.setattr(pilot, "commit", CLEAN)
    monkeypatch.setattr(pilot, "read_key", lambda _: pytest.fail("the key was read"))
    for pay in ([], ["--pay"]):
        assert start("run", "--branch=A0", *pay) == 2
    assert Fake.sent == []
    assert ledger().spent() == 0
    assert not (tmp_path / "record").exists()


def test_the_record_names_the_commit_wherever_it_is_started(
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pilot, "commit", CLEAN)
    monkeypatch.chdir(tmp_path)
    assert start("run", "--branch=A2", "--pay") == 0
    record = json.loads((tmp_path / "record").read_text())
    assert record["commit"] == git(repo, "rev-parse", "HEAD")
    assert ledger().spent() / NANO == pytest.approx(record["usd"])


# The record


@pytest.mark.parametrize("there", ["file", "folder", "link", "no parent", "full disk"])
def test_without_a_place_for_the_record_nothing_is_sent(
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    there: str,
) -> None:
    record, other = tmp_path / "record", tmp_path / "other"
    other.write_text("of another run")
    if there == "file":
        record.write_text("of another run")
    if there == "folder":
        record.mkdir()
    if there == "link":
        record.symlink_to(other)
    if there == "no parent":
        record = tmp_path / "missing/record"
    if there == "full disk":
        opened = os.open

        def full(path: Any, *more: Any) -> int:
            if Path(path) == record:
                raise OSError(errno.ENOSPC, "no space left")
            return opened(path, *more)

        monkeypatch.setattr(os, "open", full)
    before = everything(tmp_path)
    assert start("run", "--branch=A0", "--pay", record=record) == 2
    assert Fake.sent == []
    assert ledger().spent() == 0
    assert everything(tmp_path) == before


def test_only_the_owner_reads_the_record_whatever_the_umask_is(
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    modes: list[int] = []

    async def respond(self: Fake, request: Request) -> Response:
        modes.append((tmp_path / "record").stat().st_mode & 0o777)
        return await Oracle.respond(self, request)

    monkeypatch.setattr(Fake, "respond", respond)
    before = os.umask(0)
    try:
        assert start("run", "--branch=A2", "--pay") == 0
    finally:
        os.umask(before)
    assert set(modes) == {0o600}
    assert ledger().spent() > 0


@pytest.mark.parametrize("words", [["A9"], ["A0", "A0"], ["evaluation.A0"], ["admin"]])
def test_other_branches_send_nothing(
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    tmp_path: Path,
    words: list[str],
) -> None:
    assert start("run", *(f"--branch={w}" for w in words), "--pay") == 2
    assert Fake.sent == []
    assert ledger().spent() == 0
    assert not (tmp_path / "record").exists()


# The money


def test_the_pilot_stops_at_its_limit_and_keeps_the_record(
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    tmp_path: Path,
) -> None:
    """A price that was guessed too low does not matter: the ledger stops the run."""
    ledger().reserve("pilot", NANO - 40_000_000)
    code = start("run", "--branch=A2", "--pay", price=1e-9, repetitions=40)
    record = json.loads((tmp_path / "record").read_text())
    assert code == 1
    assert record["problem"].startswith("BudgetExceeded")
    assert 0 < len(record["answers"]) < record["planned"]
    assert ledger().spent("pilot") <= NANO
    sent = len(Fake.sent)
    assert start("run", "--branch=A2", "--pay", record=tmp_path / "second") == 2
    assert len(Fake.sent) == sent
    assert not (tmp_path / "second").exists()


@pytest.mark.parametrize("records", [("one", "one"), ("one", "two")])
def test_two_runs_at_once(
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    tmp_path: Path,
    records: tuple[str, str],
) -> None:
    """They share the limit, and never a record."""
    ledger().reserve("pilot", NANO - 40_000_000)
    with ThreadPoolExecutor(2) as pool:
        run = partial(start, "run", "--branch=A2", "--pay", price=1e-9, repetitions=40)
        codes = list(pool.map(lambda name: run(record=tmp_path / name), records))
    found = [json.loads((tmp_path / name).read_text()) for name in sorted(set(records))]
    assert sorted(codes) == ([1, 2] if len(found) == 1 else [1, 1])
    assert all(r["problem"].startswith("BudgetExceeded") for r in found)
    assert ledger().spent("pilot") <= NANO
    with pytest.raises(BudgetExceeded):
        ledger().reserve("pilot", 40_000_000)


@pytest.mark.parametrize("damage", ["older", "no mark", "text", "gone"])
def test_a_damaged_ledger_sends_nothing(
    start: Command,  # noqa: F811
    ledger: Callable[[], Ledger],
    tmp_path: Path,
    damage: str,
) -> None:
    path, mark = tmp_path / "a/ledger", tmp_path / "b/mark"
    older = path.read_bytes()
    ledger().reserve("pilot", 7)
    if damage == "older":
        path.write_bytes(older)
    if damage == "no mark":
        mark.unlink()
    if damage == "text":
        path.write_bytes(b"text\n")
    if damage == "gone":
        path.unlink()
    before = everything(tmp_path)
    for pay in ([], ["--pay"]):
        assert start("run", "--branch=A0", *pay) == 2
    assert Fake.sent == []
    assert everything(tmp_path) == before


def test_the_refusal_is_said(
    start: Command,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert start("run", "--branch=A0", "--pay") == 2
    assert capsys.readouterr().err.startswith("refused: ")
    with pytest.raises(RunInvalid, match="outside"):
        pilot.outside(pilot.ROOT / "x")
