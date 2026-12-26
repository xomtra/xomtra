"""`release.py prepare` needs a green CI of main on the checked out commit (ADR 134).

The tests run the command itself against a fake GitHub API and check that a refusal
changes no file."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SHA = "a" * 40
OTHER = "b" * 40
URL = "https://github.com/xomtra/xomtra/actions/runs/7"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_ci", REPO / "scripts" / "release.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["release_ci"] = module  # dataclasses look the module up
    spec.loader.exec_module(module)
    return module


release = _load()


class Response(io.BytesIO):
    url = ""

    def geturl(self) -> str:
        return self.url


class GitHub:
    """The answers of the API; a test changes the one it is about."""

    def __init__(self) -> None:
        self.tip = SHA
        self.runs: list[dict[str, Any]] = [self.run()]
        self.jobs = [
            {"name": name, "conclusion": "success"}
            for name in ("lint", "test", "contract (HA current)", "publish (xomtra-mcp)")
        ]
        self.required: list[dict[str, Any]] = [
            {"context": name, "integration_id": release.GITHUB_ACTIONS_APP}
            for name in ("lint", "test", "contract (HA current)", "ai-review", "leak-scan")
        ]
        self.evaluation_jobs = [
            {"name": name, "conclusion": "success"}
            for name in ("evaluation-base", "evaluation-head", "evaluation")
        ]
        self.fail: dict[str, Exception | bytes] = {}
        self.requests: list[urllib.request.Request] = []

    @staticmethod
    def run(**changes: Any) -> dict[str, Any]:
        run = {
            "id": 7,
            "path": ".github/workflows/ci.yml",
            "event": "push",
            "head_branch": "main",
            "head_sha": SHA,
            "status": "completed",
            "conclusion": "success",
            "html_url": URL,
        }
        return run | changes

    def urlopen(self, request: urllib.request.Request, timeout: float) -> Response:
        response = Response(self.answer(request))
        response.url = request.full_url
        return response

    def answer(self, request: urllib.request.Request) -> bytes:
        self.requests.append(request)
        url = urlsplit(request.full_url)
        assert url.netloc == "api.github.com"
        path = url.path.removeprefix("/repos/xomtra/xomtra/")
        query = parse_qs(url.query)
        for part, failure in self.fail.items():
            if part in path:
                if isinstance(failure, bytes):
                    return failure
                raise failure
        # One item per page: an item on a later page must not be missed.
        page = int(query.get("page", ["1"])[0])
        answer: Any
        if path == "git/ref/heads/main":
            answer = {"object": {"sha": self.tip}}
        elif path == "actions/runs":
            answer = {"total_count": len(self.runs), "workflow_runs": self.runs[page - 1 : page]}
        elif path == "actions/runs/8/jobs":
            jobs = self.evaluation_jobs
            answer = {"total_count": len(jobs), "jobs": jobs[page - 1 : page]}
        elif path == "actions/runs/7/jobs":
            answer = {"total_count": len(self.jobs), "jobs": self.jobs[page - 1 : page]}
        elif path == "rules/branches/main":
            rules = [
                {"type": "deletion"},
                *(
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [check]},
                    }
                    for check in self.required
                ),
            ]
            answer = rules[page - 1 : page]
        else:
            raise AssertionError(path)
        return json.dumps(answer).encode()


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> GitHub:
    fake = GitHub()
    monkeypatch.setattr(release.urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setattr(release, "_head", lambda: SHA)
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return fake


@pytest.fixture
def prepared(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The versions `prepare` was allowed to write."""
    versions: list[str] = []

    def prepare(version: Any, **_: Any) -> list[str]:
        versions.append(version.semver)
        return []

    monkeypatch.setattr(release, "prepare", prepare)
    return versions


@pytest.mark.parametrize("version", ["0.2.0", "0.2.0-rc.1"])
def test_green_main_is_prepared(
    github: GitHub, prepared: list[str], capsys: pytest.CaptureFixture[str], version: str
) -> None:
    assert release.main(["prepare", version]) == 0
    assert prepared == [version]
    assert capsys.readouterr().out.count(URL) == 2  # the check and the text for the PR
    assert all(r.get_header("Authorization") is None for r in github.requests)


def _set(**values: Any) -> Callable[[GitHub], None]:
    return lambda github: github.__dict__.update(values)


def _http(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api.github.com", code, "no", None, None)  # type: ignore[arg-type]


REFUSED: dict[str, tuple[Callable[[GitHub], None], str]] = {
    "HEAD is not the tip": (_set(tip=OTHER), f"tip of main on GitHub is {OTHER}:"),
    "no run": (_set(runs=[]), "no CI run"),
    "run of another commit": (_set(runs=[GitHub.run(head_sha=OTHER)]), "no CI run"),
    "run of a branch": (_set(runs=[GitHub.run(head_branch="x")]), "no CI run"),
    "run by hand, without publish": (
        _set(runs=[GitHub.run(event="workflow_dispatch")]),
        "no CI run",
    ),
    "run of another workflow": (
        _set(runs=[GitHub.run(path=".github/workflows/validation.yml")]),
        "no CI run",
    ),
    "queued": (_set(runs=[GitHub.run(status="queued", conclusion=None)]), "not finished"),
    "running": (_set(runs=[GitHub.run(status="in_progress", conclusion=None)]), "not finished"),
    **{
        str(conclusion): (_set(runs=[GitHub.run(conclusion=conclusion)]), "not green")
        for conclusion in ("failure", "cancelled", "skipped", "neutral", "timed_out", None)
    },
    "newer run red": (
        _set(runs=[GitHub.run(id=6), GitHub.run(conclusion="failure")]),
        "not green",
    ),
    "skipped job": (
        lambda g: g.jobs.append({"name": "publish (xomtra-caddy)", "conclusion": "skipped"}),
        r"publish \(xomtra-caddy\) \(skipped\)",
    ),
    "required check without a job": (
        lambda g: g.required.append({"context": "sbom", "integration_id": 15368}),
        "without a green job in the CI of main: sbom",
    ),
    "required check of another app": (
        lambda g: g.required.append({"context": "lint", "integration_id": 1}),
        "without a green job in the CI of main: lint",
    ),
    "no required checks": (_set(required=[]), "no required checks"),
    "no jobs": (_set(jobs=[]), "without a green job"),
    **{
        f"{name} on {path}": (_set(fail={path: failure}), "not verified")
        for path in ("git/ref", "actions/runs", "jobs", "rules")
        for name, failure in {
            "403": _http(403),
            "404": _http(404),
            "500": _http(500),
            "timeout": TimeoutError("timed out"),
            "no network": urllib.error.URLError("no route"),
            "not JSON": b"<html>",
            "unexpected JSON": b'{"message": "x"}',
            "null": b"null",
            "the same page forever": b'{"workflow_runs": [{}], "jobs": [{}]}',
        }.items()
    },
}


@pytest.mark.parametrize("case", REFUSED)
def test_anything_else_is_refused_and_changes_nothing(
    github: GitHub, prepared: list[str], capsys: pytest.CaptureFixture[str], case: str
) -> None:
    change, message = REFUSED[case]
    change(github)
    assert release.main(["prepare", "0.2.0"]) == 1
    assert prepared == []
    assert re.search(message, capsys.readouterr().err)


def _evaluation(github: GitHub, **changes: Any) -> None:
    """The check `evaluation` is required and has a run for the commit."""
    github.required.append({"context": "evaluation", "integration_id": 15368})
    path = ".github/workflows/evaluation.yml"
    github.runs.append(github.run(**{"id": 8, "path": path, "html_url": "evaluation"} | changes))


def test_a_required_evaluation_needs_its_own_green_run(
    github: GitHub, prepared: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    _evaluation(github)
    assert release.main(["prepare", "0.2.0"]) == 0
    assert prepared == ["0.2.0"]
    assert capsys.readouterr().out.count(URL) == 2  # the run of the CI, not of the check


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"conclusion": "failure"}, "the check evaluation of main .* is not green"),
        ({"conclusion": "cancelled"}, "the check evaluation of main .* is not green"),
        ({"status": "in_progress", "conclusion": None}, "check evaluation .* not finished"),
        ({"head_sha": OTHER}, "no check evaluation run of main"),
        ({"event": "pull_request"}, "no check evaluation run of main"),
        ({"path": ".github/workflows/evaluation-measure.yml"}, "no check evaluation run"),
    ],
)
def test_a_required_evaluation_that_is_not_green_stops(
    github: GitHub,
    prepared: list[str],
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, Any],
    message: str,
) -> None:
    _evaluation(github, **changes)
    assert release.main(["prepare", "0.2.0"]) == 1
    assert prepared == []
    assert re.search(message, capsys.readouterr().err)


def test_the_jobs_of_a_required_evaluation_are_read(
    github: GitHub, prepared: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    _evaluation(github)
    github.evaluation_jobs[2]["conclusion"] = "skipped"
    assert release.main(["prepare", "0.2.0"]) == 1
    assert r"evaluation (skipped)" in capsys.readouterr().err
    del github.evaluation_jobs[2]
    assert release.main(["prepare", "0.2.0"]) == 1
    assert "without a green job in the CI of main: evaluation:" in capsys.readouterr().err
    assert prepared == []


def test_its_run_proves_no_other_check(
    github: GitHub, prepared: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    _evaluation(github)
    github.required.append({"context": "sbom", "integration_id": 15368})
    github.evaluation_jobs.append({"name": "sbom", "conclusion": "success"})
    assert release.main(["prepare", "0.2.0"]) == 1
    assert prepared == []
    assert "without a green job in the CI of main: sbom:" in capsys.readouterr().err


def test_an_evaluation_that_is_not_required_is_not_asked_for(
    github: GitHub, prepared: list[str]
) -> None:
    _evaluation(github, conclusion="failure")
    github.required.pop()
    assert release.main(["prepare", "0.2.0"]) == 0
    assert prepared == ["0.2.0"]


def test_a_newer_green_run_replaces_a_red_one(github: GitHub, prepared: list[str]) -> None:
    github.runs = [github.run(), github.run(id=6, conclusion="failure")]
    assert release.main(["prepare", "0.2.0"]) == 0
    assert prepared == ["0.2.0"]


@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "GH_TOKEN"])
def test_a_token_is_used_when_set(
    github: GitHub, prepared: list[str], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "t")
    assert release.main(["prepare", "0.2.0"]) == 0
    assert {r.get_header("Authorization") for r in github.requests} == {"Bearer t"}


@pytest.mark.parametrize("token", ["secret\nX: y", "secret\x00", "secr\u00e9t", "secret\r\n y"])
def test_a_malformed_token_is_refused_and_not_printed(
    github: GitHub,
    prepared: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    token: str,
) -> None:
    monkeypatch.setattr(release.os, "environ", {"GITHUB_TOKEN": token})
    assert release.main(["prepare", "0.2.0"]) == 1
    out, err = capsys.readouterr()
    assert "secr" not in out + err
    assert (prepared, github.requests) == ([], [])


def test_the_other_commands_do_not_ask_github(github: GitHub) -> None:
    assert release.main(["image-tags", "v0.2.0"]) == 0
    assert github.requests == []


def test_pr_only_checks_never_run_on_main() -> None:
    """A check that also runs on a push to main must be looked for in its CI run."""
    found = set()
    for path in (REPO / ".github/workflows").glob("*.yml"):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        names = {job.get("name", key) for key, job in workflow["jobs"].items()}
        if names & release.PR_ONLY_CHECKS:
            assert "push" not in workflow[True], path.name  # YAML 1.1 reads `on` as true
            found |= names & release.PR_ONLY_CHECKS
    assert found == release.PR_ONLY_CHECKS


def test_a_check_with_a_workflow_of_its_own_runs_on_main() -> None:
    for name, path in release.OWN_WORKFLOW_CHECKS.items():
        workflow = yaml.safe_load((REPO / path).read_text(encoding="utf-8"))
        assert name in {job.get("name", key) for key, job in workflow["jobs"].items()}
        assert workflow[True]["push"] == {"branches": ["main"]}  # YAML 1.1: `on` is true
