"""What the negative tests of the workflow of the paid runs found (another session)."""

import re

import pytest

from spike.evaluation import measure
from spike.evaluation.budget import Usage
from spike.evaluation.harness import Request, Response
from spike.evaluation.tests.test_harness import use
from spike.evaluation.tests.test_measure import (  # noqa: F401
    JOB,
    PATH,
    Command,
    Fake,
    other,
    start,
)
from spike.evaluation.tests.test_trial import SEED
from spike.synth import Shape, make


def test_n434_1_no_secret_of_another_workflow() -> None:
    """GitHub takes a secret of the repository when the environment has none of that name:
    without the own key, or after it was removed, the one of the AI review would pay."""
    mine = set(re.findall(r"secrets\.(\w+)", PATH.read_text("utf-8")))
    for file in PATH.parent.glob("*.yml"):
        if file != PATH:
            theirs = set(re.findall(r"secrets\.(\w+)", file.read_text("utf-8")))
            assert not mine & theirs, file.name


def test_n434_2_the_approval_is_checked() -> None:
    """An environment without its rules lets every run pass, and nothing here would say so."""
    before = JOB["steps"][: [s.get("name") for s in JOB["steps"]].index("Ask")]
    assert any(re.search(r"/approvals|/environments/", str(s)) for s in before)


def test_n434_3_the_log_of_a_paid_run(
    start: Command,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    class Asks(Fake):
        async def respond(self, request: Request) -> Response:
            if len(request.messages) == 1:
                sql = "SELECT CAST(display_name AS INTEGER) FROM commvault_clients"
                return Response([use("query_sql", sql=sql)], Usage(10, 10), "tool_use")
            return await super().respond(request)

    monkeypatch.setattr(measure, "Haiku", Asks)
    assert start("--pay") == 0
    told = capfd.readouterr()
    shown = " ".join((told.out + told.err).split())
    clients = make(Shape(SEED))["commcell"]["clients"]
    assert [c["display_name"] for c in clients if c["display_name"] in shown] == []


def test_n434_4_a_plan_gets_no_key() -> None:
    (ask,) = [s for s in JOB["steps"] if s.get("name") == "Ask"]
    (key,) = [v for k, v in ask["env"].items() if "KEY" in k]
    assert "inputs.pay" in key
