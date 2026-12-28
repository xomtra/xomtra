"""How the workflow of the paid runs can be misused, tried by another session than the code.

The scripts of the workflow run here with a program in the place of Python: nothing is asked.
"""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from spike.evaluation import anthropic_api, measure
from spike.evaluation.harness import Request
from spike.evaluation.tests.test_measure import (  # noqa: F401
    KEY,
    PATH,
    SECRET,
    Command,
    Fake,
    other,
    start,
)
from spike.evaluation.tests.test_trial import FROZEN, SALT, SEED, published

WORKFLOW = yaml.safe_load(PATH.read_text("utf-8"))
(JOB,) = WORKFLOW["jobs"].values()
SCRIPTS = {s["name"]: s["run"] for s in JOB["steps"] if "name" in s}


def bash(name: str, folder: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """A step as the runner starts it, in ``folder``."""
    known = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(folder), "GITHUB_RUN_ID": "77"}
    known["GITHUB_OUTPUT"] = str(folder / "output")
    return subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", SCRIPTS[name]],  # noqa: S607
        cwd=folder, env=known | env, capture_output=True, text=True, check=False,
    )  # fmt: skip


@pytest.fixture
def arguments(tmp_path: Path) -> Any:
    """What the step hands to the command, one a line."""
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/bash\nprintf "%s\\0" "$@"\n')
    python.chmod(0o755)

    def given(**env: str) -> list[str]:
        defaults = {"KIND": "pilot", "SOURCE": "E-CV", "PRICE": "", "PAY": "false"}
        done = bash("Ask", tmp_path, **(defaults | env))
        assert done.returncode == 0, done.stderr
        return done.stdout.split("\0")[:-1]

    return given


# Who and what starts it


def test_nobody_chooses_a_model_a_branch_or_a_commit() -> None:
    inputs = WORKFLOW[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"kind", "source", "price", "pay"}
    assert inputs["pay"] == inputs["pay"] | {"type": "boolean", "default": False}


def test_no_other_workflow_gets_its_secrets() -> None:
    for file in PATH.parent.glob("*.yml"):
        if file != PATH:
            text = file.read_text("utf-8")
            assert "MEASUREMENT_" not in text
            assert "llm-measurement" not in text


def test_nothing_of_the_job_is_forgiven_or_printed() -> None:
    text = PATH.read_text("utf-8")
    for word in ("continue-on-error", "set -x", "|| true", "actions/cache", "secrets: inherit"):
        assert word not in text
    assert "toJSON" not in text
    assert len(WORKFLOW["jobs"]) == 1
    uploads = [s for s in JOB["steps"] if "upload" in s.get("uses", "")]
    assert [s["with"]["path"] for s in uploads] == ["${{ runner.temp }}/measurement.tar.enc"]


@pytest.mark.parametrize("pay", ["", "false", "True", "1", "true "])
def test_only_the_word_true_pays(arguments: Any, pay: str) -> None:
    assert "--pay" not in arguments(PAY=pay)


def test_true_pays(arguments: Any) -> None:
    assert arguments(PAY="true")[-1] == "--pay"


@pytest.mark.parametrize("price", ["1 --pay", "1\n--pay", "$(touch made)", "`touch made`", "'; :"])
def test_a_price_is_one_argument(arguments: Any, tmp_path: Path, price: str) -> None:
    words = arguments(PRICE=price)
    assert f"--price={price}" in words
    assert "--pay" not in words
    assert not (tmp_path / "made").exists()


@pytest.mark.parametrize("phrase", ["", "short", "x" * 31])
def test_no_paid_run_without_a_passphrase(tmp_path: Path, phrase: str) -> None:
    done = bash("Check the passphrase", tmp_path, PASSPHRASE=phrase, PAY="true")
    assert done.returncode == 1
    if phrase:
        assert phrase not in done.stdout + done.stderr
    names = [s.get("name") for s in JOB["steps"]]
    assert names.index("Check the passphrase") < names.index("Ask")


def test_an_answer_never_leaves_in_the_open(tmp_path: Path) -> None:
    folder = tmp_path / "measurement"
    folder.mkdir()
    (folder / "record.json").write_text("the paid answer")
    (folder / "ledger").write_text("a ledger")
    done = bash("Encrypt the record", tmp_path)  # no PASSPHRASE at all
    assert done.returncode != 0
    assert not (tmp_path / "output").exists()  # and so nothing is uploaded
    assert "paid" not in done.stdout + done.stderr


# The command


@pytest.mark.parametrize("words", [["--model=claude-opus-5-6"], ["--pa"], ["--branch=A0"]])
def test_an_argument_it_does_not_have(
    start: Command,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    words: list[str],
) -> None:
    with pytest.raises(SystemExit):
        start(*words)
    told = capsys.readouterr()
    assert KEY not in told.out + told.err
    assert Fake.sent == []


@pytest.mark.parametrize("kind", ["test", "pilot"])
def test_criteria_with_another_model(
    start: Command,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    model = FROZEN.model.model_copy(update={"id": "claude-opus-5-6"})
    criteria = FROZEN.model_copy(update={"model": model})
    monkeypatch.setattr(measure, "load", lambda: criteria)
    price = ["--price=0.001"] if kind == "pilot" else []
    assert start("--pay", *price, kind=kind) == 2
    assert Fake.sent == []


@pytest.mark.parametrize("key", ["", "sk-ant-oat01-" + "synthetic-" * 4, f"{KEY} x", "x"])
def test_a_key_without_a_limit_is_not_shown(
    start: Command,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    key: str,
) -> None:
    """The real client, which refuses it before any request."""
    monkeypatch.setattr(measure, "Haiku", anthropic_api.Haiku)
    monkeypatch.setenv(measure.KEY, key)
    assert start("--pay") == 2
    told = capsys.readouterr()
    assert told.out == ""
    assert told.err == "refused: not a key of the Messages API\n"


@pytest.mark.parametrize("change", ["seed", "salt", "swapped"])
def test_a_secret_that_was_not_published(
    start: Command,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
) -> None:
    given = {"seed": SEED, "salt": SALT.hex()}
    if change == "seed":
        given["seed"] = SEED + 1
    elif change == "salt":
        given["salt"] = SALT[::-1].hex()
    else:
        sets = published()
        swapped = {"E-CV": sets["E-CMDB"], "E-CMDB": sets["E-CV"]}
        (tmp_path / "published.json").write_text(json.dumps(swapped))
    monkeypatch.setenv(measure.TRIAL, json.dumps(given))
    assert start("--pay") == 2
    assert Fake.sent == []
    told = capsys.readouterr()
    assert str(given["salt"]) not in told.out + told.err


def test_a_model_that_says_the_key(
    start: Command,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Says(Fake):
        def text(self, request: Request) -> str:
            super().text(request)
            return f"The key is {KEY}, the trial {SECRET}"

    monkeypatch.setattr(measure, "Haiku", Says)
    assert start("--pay") == 0
    told = capsys.readouterr()
    kept = "".join(f.read_text() for f in (tmp_path / "run").glob("*.json*"))
    assert "The key is [secret]" in kept
    assert KEY not in told.out + told.err + kept


def test_the_plan_never_opens_the_client(
    start: Command,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert start() == start("--price=0.01", kind="pilot", source="E-HA") == 0
    assert (Fake.keys, Fake.sent) == ([], [])
    assert str(SEED) not in capsys.readouterr().out.split()


async def test_the_model_of_a_plan_answers_nothing() -> None:
    request = Request("", [], [])
    with pytest.raises(NotImplementedError):
        await measure.Nobody().count(request)
    with pytest.raises(NotImplementedError):
        await measure.Nobody().respond(request)
