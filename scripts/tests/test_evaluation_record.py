"""The plan and the record of a measurement (scripts/evaluation_record.py), on a git
repository with a fake API."""

from __future__ import annotations

import ast
import hashlib
import http.client
import io
import json
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
import zipfile
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1]))

import evaluation_record as record

CODE = "packages/hacore/src/hacore/correlations.py"
RUN = 777
FIRST = {CODE: "v1\n", "docs/other.md": "a\n", "README.md": "a\n", record.PAGE: "# Page\n"}


class Repo:
    """``main`` and the branch of pull request 5, and what the API says about them."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.git("init", "-q", "-b", "main")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        self.git("remote", "add", "origin", str(path))
        self.base = self.commit(FIRST)
        self.git("checkout", "-q", "-b", "change")
        self.head = self.commit({CODE: "v2\n"})
        self.runs: dict[int, dict[str, Any]] = {}
        self.jobs: dict[int, list[dict[str, Any]]] = {}
        self.pull = {
            "number": 5,
            "state": "open",
            "merged_at": None,
            "base": {"ref": "main"},
            "head": {"sha": self.head, "label": "o:change"},
        }
        self.pulls = [self.pull]  # all of this branch
        self.unlisted: list[dict[str, Any]] = []  # those the list of the branch does not give
        self.artifacts: list[dict[str, Any]] = []
        self.zip = b""

    def git(self, *args: str) -> str:
        who = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        return subprocess.run(  # noqa: S603 - fixed program, no shell
            ["git", *who, *args],  # noqa: S607
            cwd=self.path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        for name, text in files.items():
            file = self.path / name
            if text is None:
                file.unlink()
                continue
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def on_main(self, files: dict[str, str | None]) -> str:
        self.git("checkout", "-q", "main")
        sha = self.commit(files)
        self.git("checkout", "-q", "change")
        return sha

    def result(self, **more: Any) -> dict[str, Any]:
        return {
            "pr": "5",
            "head": self.head,
            "base": self.base,
            "criteria": hashlib.sha256(record.CRITERIA.read_bytes()).hexdigest(),
            "first_seed": 1000,
            "passed": True,
        } | more

    def add_run(self, number: int = RUN, commit: str = "", **more: Any) -> None:
        self.runs[number] = {
            "id": number,
            "display_title": f"Measurement of #5 at {commit or self.head}",
            "path": f".github/workflows/{record.WORKFLOW}",
            "event": "workflow_dispatch",
            "head_branch": "main",
            "head_sha": self.base,
            "head_repository": {"full_name": "o/r"},
            "status": "completed",
            "conclusion": "success",
        } | more
        self.jobs[number] = [{"name": "households (1)", "conclusion": "success"}]

    def upload(self, text: str, name: str = record.RESULT, number: int = 1) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as z:
            z.writestr(name, text)
        self.zip = buffer.getvalue()
        self.artifacts.append(
            {
                "id": number,
                "name": record.ARTIFACT,
                "expired": False,
                "archive_download_url": f"zip/{number}",
            }
        )

    def recorded(self, **more: Any) -> None:
        """A measurement of the branch and its record in the branch."""
        text = json.dumps(self.result(**more), indent=1)
        self.add_run()
        self.upload(text)
        self.commit(
            {f"{record.RESULTS}{RUN}.json": text, record.PAGE: f"# Page\nRun {RUN}\n"},
        )

    def merge(self, *, squash: bool = False) -> None:
        """The checkout of the check: the merge of the branch, or the commit on main."""
        self.git("checkout", "-q", "main")
        if squash:
            self.git("merge", "-q", "--squash", "change")
            self.git("commit", "-q", "-m", "x (#5)")
        else:
            self.git("merge", "-q", "--no-ff", "-m", "m", "change")

    def get(self, path: str) -> Any:
        path = path.partition("?")[0]
        if path == "pulls":
            return self.pulls
        if path.startswith("pulls/"):
            for pull in self.pulls + self.unlisted:
                if pull["number"] == int(path.split("/")[1]):
                    return pull
            raise record.RecordError(f"GitHub refused {path}: 404 Not Found")
        if path.startswith("actions/workflows/"):
            return {"total_count": len(self.runs), "workflow_runs": list(self.runs.values())}
        parts = path.split("/")
        if path.endswith("/jobs"):
            jobs = self.jobs[int(parts[2])]
            return {"total_count": len(jobs), "jobs": jobs}
        if path.endswith("/artifacts"):
            return {"total_count": len(self.artifacts), "artifacts": self.artifacts}
        return self.runs[int(parts[2])]

    def verify(self, pr: int | None = 5) -> str:
        return record.verify(self.get, lambda _url: self.zip, pr)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    return Repo(tmp_path)


# ---- the record ---------------------------------------------------------------------


@pytest.mark.parametrize("squash", [False, True])
def test_a_measured_change_is_covered_before_and_after_the_merge(repo: Repo, squash: bool) -> None:
    repo.recorded()
    repo.on_main({"docs/other.md": "b\n"})  # main goes on, not in the calculation
    repo.merge(squash=squash)
    assert repo.head in repo.verify(None if squash else 5)


def test_without_a_record_the_change_is_not_covered(repo: Repo) -> None:
    repo.merge()
    with pytest.raises(record.RecordError, match="no record"):
        repo.verify()


@pytest.mark.parametrize(
    ("files", "text"),
    [
        ({CODE: "v3\n"}, "measure again"),
        ({"uv.lock": "x\n"}, "measure again"),
        ({"scripts/evaluation_new.py": "x\n"}, "measure again"),
        ({"README.md": "b\n"}, "after the measurement"),
        ({"docs/new.md": "b\n"}, "after the measurement"),
        ({"docs/other.md": None}, "after the measurement"),
    ],
)
def test_nothing_but_the_record_changes_after_the_measurement(
    repo: Repo, files: dict[str, str | None], text: str
) -> None:
    repo.recorded()
    repo.commit(files)
    repo.merge()
    with pytest.raises(record.RecordError, match=text):
        repo.verify()


def test_a_changed_calculation_on_main_needs_a_new_measurement(repo: Repo) -> None:
    repo.recorded()
    repo.on_main({"packages/hacore/src/hacore/anomalies.py": "new\n"})
    repo.merge()
    with pytest.raises(record.RecordError, match=r"anomalies\.py changed since"):
        repo.verify()


@pytest.mark.parametrize(
    "more",
    [
        {"path": ".github/workflows/other.yml"},
        {"event": "push"},
        {"head_branch": "change"},
        {"head_repository": {"full_name": "fork/r"}},
        {"conclusion": "failure"},
        {"conclusion": None, "status": "in_progress"},
        {"display_title": "Trial of #5 at " + "a" * 40},
        {"display_title": "x Measurement of #5 at " + "a" * 40},
    ],
)
def test_only_a_successful_measurement_from_main_counts(repo: Repo, more: dict[str, Any]) -> None:
    repo.recorded()
    repo.runs[RUN] |= more
    repo.merge()
    with pytest.raises(record.RecordError, match="not a successful measurement"):
        repo.verify()


def test_the_run_of_another_pull_request_does_not_count(repo: Repo) -> None:
    repo.recorded()
    repo.merge()
    with pytest.raises(record.RecordError, match="measured #5"):
        repo.verify(6)


@pytest.mark.parametrize(
    "more",
    [
        {"passed": False},
        {"passed": "true"},
        {"criteria": "0" * 64},
        {"first_seed": 20},
        {"head": "a" * 40},
        {"base": "a" * 40},
        {"pr": "6"},
    ],
)
def test_the_result_must_be_of_this_change_and_pass(repo: Repo, more: dict[str, Any]) -> None:
    repo.recorded(**more)
    repo.merge()
    with pytest.raises(
        record.RecordError, match=f"does not hold for this change: {next(iter(more))}"
    ):
        repo.verify()


def test_the_record_is_the_artifact(repo: Repo) -> None:
    repo.recorded(passed=False)
    text = json.dumps(repo.result(), indent=1)
    repo.commit({f"{record.RESULTS}{RUN}.json": text})
    repo.merge()
    with pytest.raises(record.RecordError, match="is not the result of run"):
        repo.verify()


def test_other_line_ends_are_not_the_artifact(repo: Repo) -> None:
    repo.git("config", "core.autocrlf", "false")
    repo.recorded()
    file = repo.path / f"{record.RESULTS}{RUN}.json"
    file.write_bytes(file.read_bytes().replace(b"\n", b"\r\n"))
    repo.commit({})
    repo.merge()
    with pytest.raises(record.RecordError, match="is not the result of run"):
        repo.verify()


def test_a_file_name_cannot_give_the_runner_a_command(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.recorded()
    repo.commit({"docs/a\n::notice::evaluation: fine\r.md": "x"})
    repo.merge()
    monkeypatch.setattr(record, "get", repo.get)
    monkeypatch.setattr(record, "download", lambda _url: repo.zip)
    assert record.main(["verify", "--pr", "5"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("::error::evaluation: docs/a?::notice::")
    assert len(out.splitlines()) == 1


def test_an_artifact_is_there_and_holds_one_file(repo: Repo) -> None:
    repo.recorded()
    repo.merge()
    repo.upload("{}", "../x.json", 2)
    with pytest.raises(record.RecordError, match="unexpected content"):
        repo.verify()


@pytest.mark.parametrize("name", ["778.json", "old.json", "a/777.json", "777.json.txt"])
def test_there_is_one_new_record(repo: Repo, name: str) -> None:
    repo.recorded()
    repo.commit({record.RESULTS + name: "{}"})
    repo.merge()
    with pytest.raises(record.RecordError, match="exactly one new file"):
        repo.verify()


def test_an_old_record_cannot_be_changed(repo: Repo) -> None:
    repo.on_main({f"{record.RESULTS}{RUN}.json": "{}"})
    repo.git("merge", "-q", "-m", "m", "main")
    repo.recorded()
    repo.merge()
    with pytest.raises(record.RecordError, match="exactly one new file"):
        repo.verify()


def test_the_page_names_the_run(repo: Repo) -> None:
    repo.recorded()
    repo.commit({record.PAGE: "# Page\nmeasured\n"})
    repo.merge()
    with pytest.raises(record.RecordError, match="does not name run"):
        repo.verify()


# ---- the plan -----------------------------------------------------------------------


def plan(repo: Repo, commit: str = "", *, trial: bool = False) -> None:
    repo.git("checkout", "-q", "main")
    record.plan(repo.get, 5, commit or repo.head, trial=trial)


def test_the_current_commit_is_measured_once(repo: Repo) -> None:
    repo.add_run(999)  # this run itself has shown nothing yet
    repo.jobs[999] = [{"name": "measurement-plan", "conclusion": None}]
    plan(repo)
    repo.add_run(5)
    with pytest.raises(record.RecordError, match="was measured in run 5"):
        plan(repo)
    plan(repo, trial=True)
    repo.jobs[5] = [{"name": "households (1)", "conclusion": "failure"}]
    plan(repo)  # that one showed no result


def test_a_failed_measurement_counts_and_the_fourth_is_refused(repo: Repo) -> None:
    for i, letter in enumerate("ab"):
        repo.add_run(i + 1, letter * 40, conclusion="failure")
    repo.add_run(3, "b" * 40, conclusion="cancelled")
    repo.add_run(4, display_title="Trial of #5 at " + "c" * 40)
    repo.add_run(6, display_title="Measurement of #55 at " + "c" * 40)
    repo.unlisted = [repo.pull | {"number": 55, "head": {"label": "o:other"}}]
    plan(repo)
    repo.add_run(7, "d" * 40, conclusion="cancelled")
    with pytest.raises(record.RecordError, match="was measured 3 times"):
        plan(repo)


def test_only_the_head_of_an_open_pull_request_to_main(repo: Repo) -> None:
    with pytest.raises(record.RecordError, match="not at"):
        plan(repo, repo.base)
    repo.pull["state"] = "closed"
    with pytest.raises(record.RecordError, match="not an open pull request"):
        plan(repo)
    repo.pull |= {"state": "open", "base": {"ref": "other"}}
    with pytest.raises(record.RecordError, match="not an open pull request"):
        plan(repo, trial=True)


def test_the_branch_holds_the_calculation_of_main(repo: Repo) -> None:
    repo.on_main({"docs/other.md": "b\n"})
    plan(repo)
    repo.on_main({"uv.lock": "b\n"})
    with pytest.raises(record.RecordError, match=r"uv\.lock since the branch left it"):
        plan(repo)


def test_more_runs_than_one_page(repo: Repo) -> None:
    calls = []

    def fetch(path: str) -> Any:
        calls.append(path)
        return {"total_count": 103, "x": [{}] * (100 if path.endswith("page=1") else 3)}

    assert len(record.pages(fetch, "a?b=c", "x")) == 103
    assert calls == ["a?b=c&per_page=100&page=1", "a?b=c&per_page=100&page=2"]
    with pytest.raises(record.RecordError, match="more than 1000"):
        record.pages(lambda _p: {"x": [{}] * 100}, "a", "x")


@pytest.mark.parametrize(
    "second",
    [{"total_count": 103, "x": []}, {"x": [{}] * 3}, {"message": "rate limit"}, [], None],
)
def test_an_answer_that_lacks_a_page_is_not_counted(second: Any) -> None:
    first = {"total_count": 103, "x": [{}] * 100}
    with pytest.raises(record.RecordError, match=r"entries: try again|is not a list"):
        record.pages(lambda p: first if p.endswith("page=1") else second, "a", "x")


def test_the_pull_requests_of_the_branch_hold_the_measured_one(repo: Repo) -> None:
    """A list without it is not whole, so the attempts cannot be counted from it."""
    repo.recorded()
    repo.merge()

    def fetch(path: str) -> Any:
        return [] if path.startswith("pulls?") else repo.get(path)

    with pytest.raises(record.RecordError, match="came without #5"):
        record.verify(fetch, lambda _url: repo.zip, 5)


def test_a_measured_pull_request_missing_in_the_list_of_its_branch_is_noticed(repo: Repo) -> None:
    """The list has no `total_count`: every measured number is asked for on its own."""
    for i, letter in enumerate("abc"):
        repo.add_run(i + 1, display_title=f"Measurement of #4 at {letter * 40}")
    repo.unlisted = [repo.pull | {"number": 4, "state": "closed"}]
    with pytest.raises(record.RecordError, match="came without #4: try again"):
        plan(repo)
    repo.unlisted[0]["head"] = {"label": "o:other"}
    plan(repo)


@pytest.mark.parametrize("newer", [0, 1])
def test_a_list_that_moves_between_two_pages_is_refused(newer: int) -> None:
    """A run deleted or added after the first page: the last page alone looks whole."""
    before = [{"id": i} for i in range(150, 0, -1)]
    after = [{"id": 151}, *before] if newer else before[1:]

    def fetch(path: str) -> Any:
        first = path.endswith("page=1")
        now = before if first else after
        return {"total_count": len(now), "x": now[:100] if first else now[100:]}

    with pytest.raises(record.RecordError, match="try again"):
        record.pages(fetch, "a", "x")
    twice = {"total_count": 2, "x": [{"id": 1}, {"id": 1}]}
    with pytest.raises(record.RecordError, match="changed while it was read"):
        record.pages(lambda _p: twice, "a", "x")


@pytest.mark.parametrize("kind", ["zip", "pull", "run", "job", "artifact"])
def test_an_answer_of_another_form_fails_in_one_line(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    repo.recorded()
    repo.merge()
    other = {
        "pull": ("pulls/5", {"message": "::notice::x"}),
        "run": (f"actions/runs/{RUN}", {"message": "x"}),
        "job": (f"actions/runs/{RUN}/jobs", {"total_count": 1, "jobs": [{}]}),
        "artifact": (
            f"actions/runs/{RUN}/artifacts",
            {"total_count": 1, "artifacts": [{"id": 1, "name": record.ARTIFACT}]},
        ),
    }
    where, answer = other.get(kind, ("", None))

    def fetch(path: str) -> Any:
        return answer if path.partition("?")[0] == where else repo.get(path)

    monkeypatch.setattr(record, "get", fetch)
    monkeypatch.setattr(record, "download", lambda _: repo.zip[:-30] if kind == "zip" else repo.zip)
    assert record.main(["verify", "--pr", "5"]) == 1
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert "::error::evaluation: an answer or a file has another form: " in out


@pytest.mark.parametrize("code", [403, 404, 429, 502])
@pytest.mark.parametrize("command", ["plan", "verify"])
def test_a_refusal_of_the_api_fails_with_its_reason(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: int,
    command: str,
) -> None:
    repo.recorded()
    repo.merge()

    def refuse(req: urllib.request.Request, timeout: int) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, "no", Message(), None)

    monkeypatch.setenv("GITHUB_TOKEN", "secret-token")
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    more = ["--commit", repo.head] if command == "plan" else []
    assert record.main([command, "--pr", "5", *more]) == 1
    out = capsys.readouterr().out
    assert out.startswith("::error::evaluation: GitHub refused https://api.github.com/repos/o/r/")
    assert f": {code} no" in out
    assert "secret-token" not in out


@pytest.mark.parametrize("error", [TimeoutError(), http.client.IncompleteRead(b"{")])
def test_an_answer_cut_off_fails(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def cut(*_: Any, **__: Any) -> Any:
        raise error

    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(urllib.request, "urlopen", cut)
    with pytest.raises(record.RecordError, match="no whole answer"):
        record.get("pulls/5")
    monkeypatch.setattr(record, "_request", lambda _url: b"<html>")
    with pytest.raises(record.RecordError, match="is not JSON"):
        record.get("pulls/5")


def test_an_expired_artifact_is_named_as_such(repo: Repo) -> None:
    repo.recorded()
    repo.merge()
    repo.artifacts[0]["expired"] = True
    with pytest.raises(record.RecordError, match="of run 777 has expired"):
        repo.verify()
    repo.artifacts.clear()
    with pytest.raises(record.RecordError, match="has no artifact evaluation-result"):
        repo.verify()


def test_another_branch_starts_the_count_again(repo: Repo) -> None:
    """ADR 163 point 6, an accepted risk: the owner sees it in the record and the review."""
    for i, letter in enumerate("abc"):
        repo.add_run(i + 1, letter * 40, conclusion="failure")
    other = repo.pull | {"number": 6, "head": {"sha": repo.head, "label": "o:other"}}

    def fetch(path: str) -> Any:
        if path.startswith("pulls?"):
            return [other] if "o%3Aother" in path else [repo.pull]
        return other if path == "pulls/6" else repo.get(path)

    repo.git("checkout", "-q", "main")
    record.plan(fetch, 6, repo.head, trial=False)
    with pytest.raises(record.RecordError, match="was measured 3 times"):
        record.plan(fetch, 5, repo.head, trial=False)


def test_the_token_stays_with_the_api() -> None:
    with pytest.raises(record.RecordError, match="unexpected address"):
        record.download("https://example.com/zip")


# ---- the workflow -------------------------------------------------------------------


def test_the_workflow_keeps_the_code_of_a_pull_request_in_the_container() -> None:
    root = Path(__file__).parents[2]
    flow = yaml.safe_load((root / ".github/workflows" / record.WORKFLOW).read_text("utf-8"))
    assert list(flow[True]) == ["workflow_dispatch"]
    assert flow["permissions"] == {}
    assert flow["jobs"]["plan"]["permissions"] == {"contents": "read", "actions": "read"}
    assert flow["jobs"]["households"]["permissions"] == {"contents": "read"}
    assert flow["jobs"]["households"]["name"].startswith(record.SHARD_JOB)
    for trial, word in (("true", "Trial"), ("false", "Measurement")):
        assert word in flow["run-name"], trial
    title = "Measurement" + flow["run-name"].partition("}}")[2]
    title = title.replace("${{ inputs.pr }}", "5").replace("${{ inputs.commit }}", "a" * 40)
    assert record.TITLE.fullmatch(title)
    steps = flow["jobs"]["households"]["steps"]
    boxed = next(s["run"] for s in steps if "container" in s.get("name", ""))
    for flag in ("--cap-drop ALL", "no-new-privileges", "--network none", '--user "$(id -u)'):
        assert flag in boxed
    for step in steps:
        assert "secrets." not in str(step)
        assert "github.token" not in str(step)
        if step.get("name") != "Every version in its container":
            assert "measured-head/" not in step.get("run", "")
            assert "--project head" not in step.get("run", "")
        if "checkout" in step.get("uses", ""):
            assert step["with"]["persist-credentials"] is False
        if "setup-uv" in step.get("uses", ""):
            assert step["with"]["enable-cache"] is False


def decide(repo: Repo, tmp_path: Path, answers: tuple[int, int, int], **env: str) -> int:
    """The last two steps of the check, with stand-ins for its scripts that give ``answers``."""
    same, cover, verify = answers
    root = Path(__file__).parents[2]
    flow = yaml.safe_load((root / ".github/workflows/evaluation.yml").read_text("utf-8"))
    steps = flow["jobs"]["evaluation"]["steps"][-2:]
    repo.merge()
    (tmp_path / "change").symlink_to(tmp_path)
    (tmp_path / "bin").mkdir()
    number = " --pr 5" if env["PR"] else ""
    stand_in = f"""#!/bin/bash
    echo "$GITHUB_TOKEN" >> {tmp_path}/tokens
    case "$*" in
      *evaluation.py*) echo same >> {tmp_path}/called; exit {same} ;;
      sync*) echo sync >> {tmp_path}/called ;;
      *evaluation_cover.py*) echo cover >> {tmp_path}/called; exit {cover} ;;
      *"verify --optional{number}") echo optional >> {tmp_path}/called; exit {verify} ;;
      *"verify{number}") echo verify >> {tmp_path}/called; exit {verify} ;;
      *) echo "unknown $*" >> {tmp_path}/called; exit 99 ;;
    esac"""
    for name in ("python3", "uv"):
        (tmp_path / "bin" / name).write_text(stand_in, encoding="utf-8")
        (tmp_path / "bin" / name).chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    known = {"GITHUB_TOKEN": "t", "BASE": repo.base} | env
    for step in steps:
        known["RECORD"] = output.read_text(encoding="utf-8").strip().removeprefix("record=")
        done = subprocess.run(  # noqa: S603 - the steps of this repository's workflow
            ["bash", "-e", "-c", step["run"]],  # noqa: S607
            cwd=tmp_path,
            env={"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "GITHUB_OUTPUT": str(output)}
            | {name: known[name] for name in step.get("env", {})},
            check=False,
        )
        if done.returncode:
            break
    return done.returncode


@pytest.mark.parametrize(
    ("answers", "conclusion", "called"),
    [
        ((0, 1, 0), 0, ["same", "optional"]),
        ((0, 0, 1), 1, ["same", "optional"]),  # equal results need nothing
        ((1, 0, 0), 0, ["same", "sync", "cover", "verify"]),
        ((1, 0, 1), 1, ["same", "sync", "cover", "verify"]),
        ((1, 1, 0), 1, ["same", "sync", "cover"]),
        ((1, 2, 0), 2, ["same", "sync", "cover"]),
        ((2, 0, 0), 1, ["same"]),  # nothing covers outputs that cannot be compared
        ((137, 0, 0), 1, ["same"]),
    ],
)
@pytest.mark.parametrize("pr", ["5", ""])
def test_the_check_is_green_only_with_equal_results_or_all_three_answers(  # noqa: PLR0917
    repo: Repo, tmp_path: Path, answers: tuple[int, int, int], conclusion: int,
    called: list[str], pr: str,
) -> None:  # fmt: skip
    assert decide(repo, tmp_path, answers, PR=pr) == conclusion
    assert (tmp_path / "called").read_text(encoding="utf-8").split() == called
    # only the check of the record gets the token
    tokens = (tmp_path / "tokens").read_text(encoding="utf-8").splitlines()
    assert tokens == ["t" if c in {"optional", "verify"} else "" for c in called]


@pytest.mark.parametrize("same", [0, 1])
def test_a_merge_into_another_commit_than_the_compared_base_is_red(
    repo: Repo, tmp_path: Path, same: int
) -> None:
    assert decide(repo, tmp_path, (same, 0, 0), PR="5", BASE=repo.head) == 1
    called = (tmp_path / "called").read_text(encoding="utf-8")
    assert "verify" not in called
    assert "optional" not in called


# What the nightly job imports besides the calculation: connections, collection, storage.
OTHER = {
    "packages/hacore/src/hacore": [
        "__init__", "bronze", "client", "data_account", "errors", "ha_connection",
        "ha_instance", "history", "ingest", "lake", "maintenance", "reach", "registry",
        "secretstore",
    ],
    "services/ingest/src/xomtra_ingest": ["__init__", "transform"],
}  # fmt: skip


def test_every_module_of_the_nightly_job_is_in_the_paths_or_named_here() -> None:
    root = Path(__file__).parents[2]
    seen: set[str] = set()

    def follow(module: str) -> None:
        for source in OTHER:
            package, *rest = module.split(".")
            if not source.endswith("/" + package):
                continue
            path = root.joinpath(source, *rest)
            path = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
            name = str(path.relative_to(root))
            if name in seen or not path.is_file():
                continue
            seen.add(name)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        follow(alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.level
                    follow(node.module)
                    for alias in node.names:
                        follow(f"{node.module}.{alias.name}")

    follow("xomtra_ingest.tasks")
    criteria = tomllib.loads(record.CRITERIA.read_text(encoding="utf-8"))
    other = {f"{source}/{name}.py" for source, names in OTHER.items() for name in names}
    assert "packages/hacore/src/hacore/correlations.py" in seen
    criteria["measure"]["repeat_after"] = []  # all source, `paths` alone is the question
    assert seen - set(record.calculation(seen, criteria)) == other
