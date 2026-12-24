"""The command of the pilot with a fake model: no key works and no request leaves the process."""

import asyncio
import json
import signal
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, ClassVar, Self

import pytest

from spike.evaluation import pilot
from spike.evaluation.budget import NANO, Ledger
from spike.evaluation.criteria import load
from spike.evaluation.harness import Request, Response, RunInvalid
from spike.evaluation.home_questions import generated
from spike.evaluation.tests.test_runner import Oracle

KEY = "sk-ant-api03-" + "synthetic-" * 4
CLEAN = pilot.commit
type Command = Callable[..., int]


class Fake(Oracle):
    """In the place of the client; keeps the keys it was given and what it was asked."""

    keys: ClassVar[list[str]] = []
    sent: ClassVar[list[Request]] = []

    def __init__(self, key: str) -> None:
        super().__init__(generated().questions)
        self.keys.append(key)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None: ...

    async def respond(self, request: Request) -> Response:
        self.sent.append(request)
        return await super().respond(request)


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Command:
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
    (tmp_path / "key").write_text(KEY)
    (tmp_path / "key").chmod(0o600)
    monkeypatch.setattr(Fake, "keys", [])
    monkeypatch.setattr(Fake, "sent", [])
    monkeypatch.setattr(pilot, "Haiku", Fake)
    monkeypatch.setattr(pilot, "commit", lambda: "abc")
    files = {"ledger": tmp_path / "a/ledger", "mark": tmp_path / "b/mark"}
    more = {"key": tmp_path / "key", "record": tmp_path / "record", "seed": 7, "price": 0.001}

    def command(name: str, *words: str, **changed: Any) -> int:
        given = (files if name == "create" else files | more) | changed
        return pilot.main([name, *(f"--{k}={v}" for k, v in given.items()), *words])

    return command


def test_without_pay_nothing_is_sent(
    start: Command, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert start("create") == 0
    assert start("run", "--branch=A0", "--branch=A2") == 0
    assert "nothing was sent" in capsys.readouterr().out
    assert Fake.sent == []
    assert not (tmp_path / "record").exists()


def test_a_paid_run_leaves_a_record_only_its_owner_reads(start: Command, tmp_path: Path) -> None:
    assert start("create") == 0
    assert start("run", "--branch=A2", "--pay") == 0
    record = json.loads((tmp_path / "record").read_text())
    assert (record["valid"], record["commit"], record["seed"]) == (True, "abc", 7)
    assert len(record["answers"]) == len(Fake.sent) == len(generated().questions)
    assert (tmp_path / "record").stat().st_mode & 0o777 == 0o600
    assert Fake.keys == [KEY]
    ledger = Ledger(tmp_path / "a/ledger", load().budget_usd, tmp_path / "b/mark")
    assert ledger.spent("pilot") / NANO == pytest.approx(record["usd"])
    # The same file is never written again.
    assert start("run", "--branch=A2", "--pay") == 2
    assert len(Fake.sent) == len(record["answers"])


@pytest.fixture(autouse=True)
def signals() -> Iterator[None]:
    """The command changes them for its whole process, which here is that of all tests."""
    before = {n: signal.getsignal(n) for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    yield
    for number, handler in before.items():
        signal.signal(number, handler)


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_ctrl_c_keeps_the_answers_that_were_paid(
    start: Command, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, number: signal.Signals
) -> None:
    """Also a terminal that is closed and a job that is stopped."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    if number != signal.SIGINT:  # the tests can run under nohup
        signal.signal(number, signal.SIG_DFL)

    async def respond(self: Fake, request: Request) -> Response:
        self.sent.append(request)
        if len(self.sent) == 3:
            assert signal.getsignal(number) is not signal.SIG_DFL  # it would end the tests
            signal.raise_signal(number)
        await asyncio.sleep(0)
        return await Oracle.respond(self, request)

    monkeypatch.setattr(Fake, "respond", respond)
    assert start("create") == 0
    assert start("run", "--branch=A2", "--pay") == 1
    record = json.loads((tmp_path / "record").read_text())
    assert (record["valid"], len(record["answers"])) == (False, 2)
    assert record["problem"].startswith("CancelledError")
    assert len(Fake.sent) == 3
    assert list(tmp_path.glob("xomtra-evaluation-*")) == []


def test_a_run_started_in_the_background_can_be_stopped() -> None:
    """N424-5: a shell has it ignore Ctrl+C, which would then swallow the other signals too."""
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        pilot.as_ctrl_c()
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGINT)
    finally:
        signal.signal(signal.SIGINT, before)


def test_a_signal_that_is_ignored_stays_ignored() -> None:
    """As by nohup."""
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        pilot.as_ctrl_c()
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)


@pytest.mark.parametrize("name", ["ledger", "mark", "key", "record"])
def test_a_file_in_the_public_repository(start: Command, name: str) -> None:
    assert start("create") == 0
    inside = pilot.ROOT / "spike/of-a-run"
    assert start("run", "--branch=A0", "--pay", **{name: inside}) == 2
    assert Fake.sent == []
    assert not inside.exists()


def test_the_mark_beside_the_ledger(start: Command, tmp_path: Path) -> None:
    assert start("create", mark=tmp_path / "a/mark") == 2
    assert not (tmp_path / "a/ledger").exists()


def test_a_run_makes_no_ledger(start: Command, tmp_path: Path) -> None:
    assert start("run", "--branch=A0", "--pay") == 2
    assert Fake.sent == []
    assert not (tmp_path / "a/ledger").exists()


def test_a_second_ledger(start: Command) -> None:
    assert start("create") == 0
    assert start("create") == 2


@pytest.mark.parametrize(
    "changed", [{"price": 1}, {"price": 0}, {"price": "nan"}, {"repetitions": 0}]
)
def test_a_refused_run_leaves_no_record(
    start: Command, tmp_path: Path, changed: dict[str, Any]
) -> None:
    assert start("create") == 0
    assert start("run", "--branch=A0", "--pay", **changed) == 2
    assert Fake.sent == []
    assert not (tmp_path / "record").exists()


def test_a_key_others_can_read(start: Command, tmp_path: Path) -> None:
    assert start("create") == 0
    (tmp_path / "key").chmod(0o644)
    assert start("run", "--branch=A0", "--pay") == 2
    assert Fake.keys == []


def test_settings_of_an_installation(start: Command, monkeypatch: pytest.MonkeyPatch) -> None:
    assert start("create") == 0
    monkeypatch.setenv("XOMTRA_DATABASE_URL", "postgresql://")
    assert start("run", "--branch=A0", "--pay") == 2
    assert Fake.sent == []


def test_the_commit_of_a_changed_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*words: str) -> None:
        name = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
        subprocess.run(["git", *name, *words], cwd=tmp_path, check=True, capture_output=True)  # noqa: S603, S607

    git("init")
    git("commit", "--allow-empty", "-m", "first")
    monkeypatch.setattr(pilot, "ROOT", tmp_path)
    assert len(CLEAN()) == 40
    (tmp_path / "new.py").write_text("")
    with pytest.raises(RunInvalid, match="changes"):
        CLEAN()
