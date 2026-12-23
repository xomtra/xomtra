"""Findings of the independent negative tests of #410, each fixed.

The model is a fake one and the key is made up.
"""

import asyncio
import json
import os
import signal
from pathlib import Path
from typing import Any

import pytest

from spike.evaluation import pilot, runner
from spike.evaluation.budget import NANO, Ledger
from spike.evaluation.criteria import load
from spike.evaluation.harness import Request, Response, RunInvalid
from spike.evaluation.home_questions import generated
from spike.evaluation.tests.test_pilot import CLEAN, KEY, Command, Fake, start  # noqa: F401
from spike.evaluation.tests.test_pilot_negative import git
from spike.evaluation.tests.test_runner import Oracle

ALL = len(generated().questions)
RUN = ("run", "--branch=A2", "--pay")


def partial(folder: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (folder / "record.partial").read_text().splitlines()]


def interrupt(monkeypatch: pytest.MonkeyPatch, times: int) -> None:
    """Ctrl+C at the third request."""

    async def respond(self: Fake, request: Request) -> Response:
        self.sent.append(request)
        if len(self.sent) == 3:
            for _ in range(times):
                signal.raise_signal(signal.SIGINT)
        return await Oracle.respond(self, request)

    monkeypatch.setattr(Fake, "respond", respond)


# N410-1: what was paid for is kept


def test_every_answer_is_on_the_disk_before_the_next_request(
    start: Command,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found: list[int] = []

    async def respond(self: Fake, request: Request) -> Response:
        found.append(len(partial(tmp_path)))
        assert (tmp_path / "record.partial").stat().st_mode & 0o777 == 0o600
        return await Oracle.respond(self, request)

    monkeypatch.setattr(Fake, "respond", respond)
    assert start("create") == 0
    assert start(*RUN) == 0
    assert found == list(range(ALL))
    assert not (tmp_path / "record.partial").exists()  # the record has them all


def test_ctrl_c_during_the_summary(
    start: Command,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = runner.summary

    def summary(*given: Any) -> Any:
        signal.raise_signal(signal.SIGINT)
        return real(*given)

    monkeypatch.setattr(runner, "summary", summary)
    assert start("create") == 0
    assert start(*RUN) == 0
    assert len(json.loads((tmp_path / "record").read_text())["answers"]) == ALL


def test_ctrl_c_twice(
    start: Command,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    interrupt(monkeypatch, times=2)
    assert start("create") == 0
    assert start(*RUN) == 130
    assert ".partial" in capsys.readouterr().err
    assert len(partial(tmp_path)) == 2
    assert not (tmp_path / "record").exists()
    # The answers are never written over.
    assert start(*RUN) == 2
    assert len(partial(tmp_path)) == 2


@pytest.mark.parametrize("name", ["record", "record.partial"])
def test_a_full_disk(
    start: Command,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    opened = os.open

    def full(path: Any, *more: Any) -> int:
        return opened("/dev/full", os.O_WRONLY) if Path(path).name == name else opened(path, *more)

    monkeypatch.setattr(os, "open", full)
    assert start("create") == 0
    assert start(*RUN) == 1
    said = capsys.readouterr().err
    assert "refused" not in said
    if name == "record":
        assert "the record was not written" in said
        assert len(partial(tmp_path)) == ALL
    else:  # no further request is paid
        record = json.loads((tmp_path / "record").read_text())
        assert (record["valid"], len(record["answers"]), len(Fake.sent)) == (False, 1, 1)


def test_half_a_character_in_an_answer(
    start: Command,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = Oracle.text

    def text(self: Oracle, request: Request) -> str:
        right = real(self, request)
        return '{"text": "\ud83d"}' if len(self.asked) == 3 else right

    monkeypatch.setattr(Fake, "text", text)
    assert start("create") == 0
    assert start(*RUN) == 0
    assert len(json.loads((tmp_path / "record").read_text())["answers"]) == ALL


# N410-2: no repository at all


@pytest.mark.parametrize("name", ["ledger", "mark", "key", "record"])
@pytest.mark.parametrize("how", ["clone", "worktree"])
def test_another_checkout(start: Command, tmp_path: Path, how: str, name: str) -> None:  # noqa: F811
    repo, other = tmp_path / "repo", tmp_path / "other"
    repo.mkdir()
    git(repo, "init")
    git(repo, "commit", "--allow-empty", "-m", "first")
    git(repo, *(["clone", "."] if how == "clone" else ["worktree", "add"]), str(other))
    assert start("create") == 0
    assert start(*RUN, **{name: other / "of-a-run"}) == 2
    assert Fake.sent == []
    assert git(other, "status", "--short") == ""


def test_the_repository_under_another_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """As on a disk that knows no difference between a and A."""
    (tmp_path / "Repo").mkdir()
    (tmp_path / "other").mkdir()
    monkeypatch.setattr(pilot, "ROOT", tmp_path / "Repo")
    monkeypatch.setattr(Path, "samefile", lambda a, b: str(a).lower() == str(b).lower())
    (tmp_path / "repo").mkdir(exist_ok=True)
    with pytest.raises(RunInvalid, match="outside"):
        pilot.outside(tmp_path / "repo/x")
    assert pilot.outside(tmp_path / "other/x") == tmp_path / "other/x"


# N410-3: a key as an argument


@pytest.mark.parametrize(
    "words", [["--key", KEY], [f"--key={KEY}"], [KEY], ["--seed", KEY], ["--record", f"/x/{KEY}"]]
)
def test_a_key_as_an_argument_is_not_repeated(
    start: Command,  # noqa: F811
    capfd: pytest.CaptureFixture[str],
    words: list[str],
) -> None:
    assert start("create") == 0
    assert start(*RUN, *words) == 2
    said = capfd.readouterr()
    assert KEY not in said.out + said.err
    assert "Revoke" in said.err
    assert Fake.keys == []


# N410-4: changes git was told to overlook


@pytest.mark.parametrize("how", ["untracked", "assume", "skip", "environment"])
def test_a_hidden_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    repo, other = tmp_path / "repo", tmp_path / "other"
    for folder in (repo, other):
        folder.mkdir()
        git(folder, "init")
        (folder / "a.py").write_text("a = 1\n")
        git(folder, "add", ".")
        git(folder, "commit", "-m", folder.name)
    monkeypatch.setattr(pilot, "ROOT", repo)
    assert CLEAN() == git(repo, "rev-parse", "HEAD")
    if how == "untracked":
        git(repo, "config", "status.showUntrackedFiles", "no")
        (repo / "new.py").touch()
    else:
        (repo / "a.py").write_text("a = 2\n")
    if how == "assume":
        git(repo, "update-index", "--assume-unchanged", "a.py")
    if how == "skip":
        git(repo, "update-index", "--skip-worktree", "a.py")
    if how == "environment":
        monkeypatch.setenv("GIT_DIR", str(other / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(other))
    with pytest.raises(RunInvalid, match="changes"):
        CLEAN()


# N410-5 to 8


def test_ctrl_c_before_the_first_answer(
    start: Command,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def opened(*_: Any) -> None:
        signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(0)

    monkeypatch.setattr(runner, "_open", opened)
    assert start("create") == 0
    assert start(*RUN) == 130
    assert list(tmp_path.glob("record*")) == []


def test_the_code_outside_of_a_repository(
    start: Command,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "code").mkdir()
    monkeypatch.setattr(pilot, "ROOT", tmp_path / "code")
    monkeypatch.setattr(pilot, "commit", CLEAN)
    assert start("create") == 0
    assert start(*RUN) == 2
    assert Fake.sent == []


@pytest.mark.parametrize("content", ["{}", "[]", "null", '{"bytes": "1"}', '{"bytes": true}'])
def test_a_mark_of_another_shape(start: Command, tmp_path: Path, content: str) -> None:  # noqa: F811
    assert start("create") == 0
    (tmp_path / "b/mark").write_text(content)
    assert start(*RUN) == 2
    assert Fake.sent == []


@pytest.mark.parametrize("word", ["--pa", "--p", "--pay=no"])
def test_only_the_whole_word_pays(start: Command, word: str) -> None:  # noqa: F811
    assert start("create") == 0
    with pytest.raises(SystemExit):
        start("run", "--branch=A2", word)
    assert Fake.sent == []


def test_the_price_of_a_run_is_its_own(
    start: Command,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def respond(self: Fake, request: Request) -> Response:
        self.sent.append(request)
        if len(self.sent) == 3:  # another run books and pays
            other = Ledger(tmp_path / "a/ledger", load().budget_usd, tmp_path / "b/mark")
            other.settle(other.reserve("pilot", NANO // 5), NANO // 10)
        return await Oracle.respond(self, request)

    monkeypatch.setattr(Fake, "respond", respond)
    assert start("create") == 0
    assert start(*RUN) == 0
    record = json.loads((tmp_path / "record").read_text())
    own = sum(a["transcript"]["nano_usd"] for a in record["answers"])
    assert record["usd"] == pytest.approx(own / NANO)
