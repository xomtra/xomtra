"""The command and the workflow of a paid run, with a fake model: no request leaves the process."""

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ClassVar, Self

import pytest
import yaml

from spike.evaluation import backups, exam, home_questions, measure, trial
from spike.evaluation.criteria import Criteria
from spike.evaluation.harness import Request, Response
from spike.evaluation.home import Place
from spike.evaluation.tests.test_runner import Oracle
from spike.evaluation.tests.test_trial import FROZEN, OPEN, SALT, SEED, other, published, whole
from spike.evaluation.trial import Trial

__all__ = ["other"]
KEY = "sk-ant-api03-" + "synthetic-" * 4
SECRET = json.dumps({"seed": SEED, "salt": SALT.hex()})
PATH = Path(__file__).parents[3] / ".github/workflows/llm-measurement.yml"
TEXT = PATH.read_text("utf-8")
WORKFLOW = yaml.safe_load(TEXT)
(JOB,) = WORKFLOW["jobs"].values()
type Command = Callable[..., int]


class Fake(Oracle):
    keys: ClassVar[list[str]] = []
    sent: ClassVar[list[Request]] = []
    fails: ClassVar[list[BaseException]] = []

    def __init__(self, key: str) -> None:
        sets = [whole(s) for s in exam.AUTHORS] + [
            backups.generated(s).questions for s in exam.AUTHORS
        ]
        super().__init__([q for s in [*sets, home_questions.generated().questions] for q in s])
        self.keys.append(key)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None: ...

    async def respond(self, request: Request) -> Response:
        self.sent.append(request)
        if self.fails and len(self.sent) > 4:
            raise self.fails[0]
        return await super().respond(request)


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other: object) -> Command:
    @contextmanager
    def quick(given: Trial, _: Criteria, names: Sequence[str]) -> Iterator[Place]:
        with backups.lake(given.shape) as con:
            yield backups.instance(con, names)

    (tmp_path / "published.json").write_text(json.dumps(published()))
    monkeypatch.setattr(trial, "place", quick)
    monkeypatch.setattr(measure, "PUBLISHED", tmp_path / "published.json")
    monkeypatch.setattr(measure, "Haiku", Fake)
    monkeypatch.setattr(measure, "commit", lambda: "abc")
    monkeypatch.setattr(measure, "load", lambda: FROZEN)
    monkeypatch.setattr(measure, "as_ctrl_c", lambda: None)
    for name in ("keys", "sent", "fails"):
        monkeypatch.setattr(Fake, name, [])
    monkeypatch.setenv(measure.KEY, KEY)
    monkeypatch.setenv(measure.TRIAL, SECRET)
    folder = tmp_path / "run"
    folder.mkdir()

    def command(*words: str, kind: str = "test", source: str = "E-CV") -> int:
        given = [f"--kind={kind}", f"--source={source}", "--seed=5", f"--folder={folder}"]
        return measure.main(["run", *given, *words])

    return command


def refused(start: Command, capsys: pytest.CaptureFixture[str], *words: str, **more: str) -> None:
    assert start(*words, "--pay", **more) == 2
    assert (Fake.sent, capsys.readouterr().out) == ([], "")


def test_a_paid_test_run(
    start: Command, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert start("--pay") == 0
    told = capsys.readouterr()
    shown = json.loads(told.out)
    assert (shown["phase"], shown["answered"], shown["results"]["passed"]) == (
        "test_runs",
        36,
        True,
    )
    for secret in (KEY, SALT.hex(), *(q.id for q in whole())):
        assert secret not in told.out + told.err
    # Alone, not within a longer number: a cost may end in the same digits.
    assert not re.search(rf"(?<![\d.]){SEED}(?![\d.])", told.out + told.err)
    record = tmp_path / "run/record.json"
    assert len(json.loads(record.read_text())["answers"]) == 36
    assert len((tmp_path / "run/answers.jsonl").read_text().splitlines()) == 36
    assert record.stat().st_mode & 0o777 == 0o600
    assert Fake.keys == [KEY]
    assert not {measure.KEY, measure.TRIAL} & set(os.environ)


@pytest.mark.parametrize(("source", "branches"), [("E-HA", 3), ("E-CMDB", 1)])
def test_a_pilot_asks_every_branch(
    start: Command, capsys: pytest.CaptureFixture[str], source: str, branches: int
) -> None:
    assert start("--price=0.001", "--pay", kind="pilot", source=source) == 0
    shown = json.loads(capsys.readouterr().out)
    assert (shown["phase"], len(shown["results"]) >= branches) == ("pilot", True)
    known = home_questions.generated() if source == "E-HA" else backups.generated(source)
    assert shown["planned"] == branches * len(known.questions)


def test_without_pay_no_key_is_needed(
    start: Command, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(measure.KEY)
    assert start() == 0
    assert "36 answers" in (out := capsys.readouterr().out)
    assert "nothing was sent" in out
    assert (Fake.keys, Fake.sent) == ([], [])


def test_open_criteria(
    start: Command, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(measure, "load", lambda: OPEN)
    refused(start, capsys)


@pytest.mark.parametrize(
    "secret",
    ["", "{}", "null", SECRET.replace("00", "0", 1), SECRET.replace("41", '"41"'), f"{SECRET}x"],
)
def test_a_wrong_secret_is_not_repeated(
    start: Command,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    secret: str,
) -> None:
    monkeypatch.setenv(measure.TRIAL, secret)
    assert start("--pay") == 2
    told = capsys.readouterr()
    assert told.out == ""
    assert "cannot be read" in told.err
    assert SALT.hex()[4:] not in told.err
    assert Fake.sent == []


@pytest.mark.parametrize("text", [None, "", "[]", "{}"])
def test_no_fingerprint(
    start: Command, tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str | None
) -> None:
    file = tmp_path / "published.json"
    file.unlink()
    if text is not None:
        file.write_text(text)
    refused(start, capsys)


def test_the_price_is_that_of_the_phase(start: Command, capsys: pytest.CaptureFixture[str]) -> None:
    refused(start, capsys, "--price=0.00001")  # a test run has the one of the criteria
    refused(start, capsys, kind="pilot")
    refused(start, capsys, "--price=nan", kind="pilot")
    refused(start, capsys, "--price=1", kind="pilot")  # more than the limit of the phase


def test_no_test_run_of_the_home(start: Command, capsys: pytest.CaptureFixture[str]) -> None:
    refused(start, capsys, source="E-HA")


def test_a_second_run_in_the_same_folder(
    start: Command, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert start("--pay") == 0
    capsys.readouterr()
    asked = len(Fake.sent)
    monkeypatch.setenv(measure.KEY, KEY)
    monkeypatch.setenv(measure.TRIAL, SECRET)
    assert start("--pay") == 2
    assert len(Fake.sent) == asked


@pytest.mark.parametrize("error", [ValueError(f"client-7 {KEY}"), KeyboardInterrupt()])
def test_what_was_paid_is_kept(
    start: Command,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
) -> None:
    Fake.fails.append(error)
    assert start("--pay") in {1, 130}
    told = capsys.readouterr()
    assert "client-7" not in told.out + told.err
    kept = "".join(f.read_text() for f in (tmp_path / "run").glob("*.json*"))
    assert '"question"' in kept
    assert KEY not in kept


def test_an_unexpected_error_says_only_its_kind(
    start: Command, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_: object) -> None:
        raise LookupError("How many jobs of client-7 failed?")

    monkeypatch.setattr(trial, "place", broken)
    assert start("--pay") == 2
    assert capsys.readouterr().err == "refused: the run did not open: LookupError\n"
    monkeypatch.setattr(measure, "setup_of", broken)
    assert start("--pay") == 2
    assert capsys.readouterr().err == "failed: LookupError\n"


def test_the_seed_is_drawn_once_and_fits(
    start: Command,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "trial.json"
    assert measure.main(["draw", f"--out={out}"]) == 0
    shown = capsys.readouterr().out
    assert set(json.loads(shown)) == set(exam.AUTHORS)
    assert out.stat().st_mode & 0o777 == 0o600
    found = json.loads(out.read_text())
    assert str(found["seed"]) not in shown
    assert found["salt"] not in shown
    assert found["seed"] > 2**40
    (tmp_path / "published.json").write_text(shown)
    monkeypatch.setenv(measure.TRIAL, out.read_text())
    assert start() == 0
    assert measure.main(["draw", f"--out={out}"]) == 2
    assert json.loads(out.read_text()) == found


def test_no_seed_before_the_freeze(
    start: Command, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(measure, "load", lambda: OPEN)
    assert measure.main(["draw", f"--out={tmp_path / 'trial.json'}"]) == 2
    assert not (tmp_path / "trial.json").exists()


# The workflow


def test_only_by_hand_from_main_and_never_again() -> None:
    assert set(WORKFLOW[True]) == {"workflow_dispatch"}  # YAML reads "on" as true
    assert JOB["if"] == "github.ref == 'refs/heads/main' && github.run_attempt == 1"
    assert JOB["environment"] == "llm-measurement"
    assert WORKFLOW["concurrency"] == {"group": "llm-measurement", "cancel-in-progress": False}


def test_it_may_only_read_the_repository() -> None:
    assert (WORKFLOW["permissions"], JOB["permissions"]) == (
        {},
        {"contents": "read", "actions": "read"},
    )
    (checkout,) = [s for s in JOB["steps"] if "checkout" in s.get("uses", "")]
    assert checkout["with"] == {"persist-credentials": False}  # and so main, no other ref
    for step in JOB["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"])


def test_each_secret_goes_to_its_steps_only() -> None:
    assert "env" not in JOB
    assert "env" not in WORKFLOW
    steps = {s.get("name", s.get("uses")): str(s) for s in JOB["steps"]}
    found = {
        name: {s for s, text in steps.items() if f"secrets.{name}" in text}
        for name in re.findall(r"secrets\.(\w+)", TEXT)
    }
    assert found == {
        "MEASUREMENT_API_KEY": {"Ask"},
        "MEASUREMENT_TRIAL": {"Ask"},
        "MEASUREMENT_PASSPHRASE": {"Check the passphrase", "Encrypt the record"},
    }
    for step in JOB["steps"]:
        assert "${{" not in step.get("run", "")  # an input is data, never a part of a script


@pytest.mark.parametrize(
    ("answer", "passes"),
    [
        ([{"state": "approved", "environments": [{"name": "llm-measurement"}]}], True),
        ([{"state": "rejected", "environments": [{"name": "llm-measurement"}]}], False),
        ([{"state": "approved", "environments": [{"name": "release"}]}], False),
        ([], False),
        (None, False),
    ],
)
def test_a_run_nobody_approved_ends(tmp_path: Path, answer: Any, passes: bool) -> None:
    """The step itself, with a program in the place of ``gh`` that gives jq the answer."""
    step = JOB["steps"][0]  # before anything else, and so before every secret
    assert step["name"] == "Check the approval"
    gh = tmp_path / "gh"
    given = "exit 1" if answer is None else f"jq \"$4\" <<<'{json.dumps(answer)}'"
    gh.write_text(
        f'#!/bin/bash\n[ "$2" = repos/x/y/actions/runs/77/approvals ] || exit 1\n{given}\n'
    )
    gh.chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_RUN_ID": "77"}
    done = subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", step["run"]],  # noqa: S607
        env=env | {"GITHUB_REPOSITORY": "x/y"}, capture_output=True, check=False,
    )  # fmt: skip
    assert (done.returncode == 0) is passes


@pytest.mark.parametrize("kind", ["test", "pilot"])
def test_what_others_print_goes_to_the_file(
    start: Command,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    async def noisy(*_: object) -> str:
        print("client-7")
        print("client-7", file=sys.stderr)
        os.write(2, b"client-8\n")
        return "the plan"

    monkeypatch.setattr(measure, "measure", noisy)
    assert start(kind=kind) == 0
    assert capfd.readouterr() == ("the plan\n", "")
    assert (log := tmp_path / "run/log.txt").read_text().count("client-") == 3
    assert log.stat().st_mode & 0o777 == 0o600


def test_the_artifact_is_encrypted(tmp_path: Path) -> None:
    """The step itself, and the command of the documentation that opens the file again."""
    (step,) = [s for s in JOB["steps"] if s.get("name") == "Encrypt the record"]
    (upload,) = [s for s in JOB["steps"] if "upload-artifact" in s.get("uses", "")]
    assert upload["with"]["path"] == "${{ runner.temp }}/measurement.tar.enc"
    folder = tmp_path / "measurement"
    output = tmp_path / "output"
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output)}
    env["PASSPHRASE"] = "synthetic " * 4

    def bash(script: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(  # noqa: S603
            ["bash", "-e", "-c", script],  # noqa: S607
            cwd=tmp_path, env=env, capture_output=True, check=True,
        )  # fmt: skip

    bash(step["run"])  # nobody approved the run, so it has no folder
    folder.mkdir()
    bash(step["run"])
    assert not output.exists()  # nothing was asked
    (folder / "answers.jsonl").write_text("the paid answer")
    assert b"paid" not in bash(step["run"]).stdout
    assert output.read_text() == "made=true\n"
    assert b"paid" not in (tmp_path / "measurement.tar.enc").read_bytes()
    readme = (Path(measure.__file__).parent / "README.md").read_text("utf-8")
    (line,) = [x for x in readme.splitlines() if x.startswith("openssl enc -d")]
    assert b"the paid answer" in bash(f"{line} -pass env:PASSPHRASE | tar -xO").stdout


@pytest.mark.parametrize("phrase", ["", "x" * 31])
def test_what_a_plan_left_is_not_kept_under_an_empty_passphrase(
    tmp_path: Path, phrase: str
) -> None:
    """Without pay no step before asks for one, and openssl would take it."""
    (step,) = [s for s in JOB["steps"] if s.get("name") == "Encrypt the record"]
    folder, output = tmp_path / "measurement", tmp_path / "output"
    folder.mkdir()
    (folder / "log.txt").write_text("client-7")
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output)}
    done = subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", step["run"]],  # noqa: S607
        env=env | {"PASSPHRASE": phrase}, capture_output=True, check=False,
    )  # fmt: skip
    assert done.returncode == 1
    assert b"nothing leaves the runner" in done.stdout
    assert not output.exists()
    assert not (tmp_path / "measurement.tar.enc").exists()
