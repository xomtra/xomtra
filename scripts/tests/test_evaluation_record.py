"""The plan and the record of a measurement (scripts/evaluation_record.py), on a git
repository with a fake API."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import zipfile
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
            return next(p for p in self.pulls if p["number"] == int(path.split("/")[1]))
        if path.startswith("actions/workflows/"):
            return {"workflow_runs": list(self.runs.values())}
        parts = path.split("/")
        if path.endswith("/jobs"):
            return {"jobs": self.jobs[int(parts[2])]}
        if path.endswith("/artifacts"):
            return {"artifacts": self.artifacts}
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
    repo.artifacts[0]["expired"] = True
    with pytest.raises(record.RecordError, match="has no artifact"):
        repo.verify()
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
        return {"x": [{}] * (100 if path.endswith("page=1") else 3)}

    assert len(record.pages(fetch, "a?b=c", "x")) == 103
    assert calls == ["a?b=c&per_page=100&page=1", "a?b=c&per_page=100&page=2"]
    with pytest.raises(record.RecordError, match="more than 1000"):
        record.pages(lambda _p: {"x": [{}] * 100}, "a", "x")


def test_the_token_stays_with_the_api() -> None:
    with pytest.raises(record.RecordError, match="unexpected address"):
        record.download("https://example.com/zip")


# ---- the workflow -------------------------------------------------------------------


def test_the_workflow_keeps_the_code_of_a_pull_request_in_the_container() -> None:
    root = Path(__file__).parents[2]
    flow = yaml.safe_load((root / ".github/workflows" / record.WORKFLOW).read_text("utf-8"))
    assert list(flow[True]) == ["workflow_dispatch"]
    assert flow["permissions"] == {}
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
