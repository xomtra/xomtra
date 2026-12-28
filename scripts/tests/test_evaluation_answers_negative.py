"""Independent negative tests of what the check ``evaluation`` makes of the answers of GitHub
and of its permissions (ADR 163 points 6 to 8), written by another session than the code."""

from __future__ import annotations

import copy
import http.client
import io
import json
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

import evaluation_record as record
import test_evaluation_record as fake

repo = fake.repo  # a fixture
Repo = fake.Repo
RUN = fake.RUN
FLOWS = Path(__file__).parents[2] / ".github/workflows"
READ = {"contents": "read"}


# ---- permissions --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "job"), [("evaluation.yml", "evaluation"), ("evaluation-measure.yml", "plan")]
)
def test_one_job_of_each_workflow_reads_the_runs_and_nothing_writes(name: str, job: str) -> None:
    flow = yaml.safe_load((FLOWS / name).read_text("utf-8"))
    assert flow["permissions"] == {}
    assert {n: j["permissions"] for n, j in flow["jobs"].items()} == {
        n: READ | ({"actions": "read"} if n == job else {}) for n in flow["jobs"]
    }
    for other, content in flow["jobs"].items():
        assert "secrets" not in str(content)
        assert "uses" not in content  # no called workflow with permissions of its own
        assert ("github.token" in str(content)) == (other == job)


# ---- an answer that is not whole ----------------------------------------------------

Fetch = Callable[[str], Any]
LISTS = {"runs?": "workflow_runs", "/jobs?": "jobs", "/artifacts?": "artifacts"}


def changed(repo: Any, part: str, change: Callable[[Any], Any]) -> Fetch:
    """The API, with another answer to every address that holds ``part``."""

    def fetch(path: str) -> Any:
        answer = copy.deepcopy(repo.get(path))
        return change(answer) if part in path else answer

    return fetch


def ready(repo: Any) -> None:
    repo.recorded()
    repo.merge()


def verify(repo: Any, fetch: Fetch) -> str:
    return record.verify(fetch, lambda _url: repo.zip, 5)


@pytest.mark.parametrize("part", LISTS)
@pytest.mark.parametrize("count", [0, 2, 101, None, "1"])
def test_a_list_of_another_length_than_it_says_is_refused(repo: Any, part: str, count: Any) -> None:
    ready(repo)
    assert verify(repo, repo.get)
    with pytest.raises(record.RecordError, match="entries: try again"):
        verify(repo, changed(repo, part, lambda a: a | {"total_count": count}))


@pytest.mark.parametrize("part", LISTS)
@pytest.mark.parametrize("answer", [[], {}, None, "", {"message": "Moved"}], ids=repr)
def test_another_kind_of_answer_is_no_empty_list(repo: Any, part: str, answer: Any) -> None:
    ready(repo)
    with pytest.raises(record.RecordError, match="is not a list"):
        verify(repo, changed(repo, part, lambda _: answer))


@pytest.mark.parametrize("answer", [{}, None, {"items": []}], ids=repr)
def test_pull_requests_that_are_no_list_are_refused(repo: Any, answer: Any) -> None:
    ready(repo)
    with pytest.raises(record.RecordError, match="is not a list"):
        verify(repo, changed(repo, "pulls?", lambda _: answer))


def test_only_other_pull_requests_of_the_branch_are_not_the_whole_list(repo: Any) -> None:
    ready(repo)
    with pytest.raises(record.RecordError, match="came without #5"):
        verify(repo, changed(repo, "pulls?", lambda a: [a[0] | {"number": 55}]))


def test_the_plan_needs_whole_answers_too(repo: Any) -> None:
    repo.add_run(1, "a" * 40)
    repo.git("checkout", "-q", "main")
    record.plan(repo.get, 5, repo.head, trial=False)
    for part, change, reason in (
        ("runs?", lambda a: a | {"workflow_runs": []}, "0 of 1 entries"),
        ("/jobs?", lambda a: a | {"jobs": []}, "0 of 1 entries"),
        ("pulls?", lambda _: [], "came without #5"),
    ):
        with pytest.raises(record.RecordError, match=reason):
            record.plan(changed(repo, part, change), 5, repo.head, trial=False)


def test_an_attempt_on_a_later_page_counts(repo: Any) -> None:
    """Three commits were measured before the last hundred trials."""
    for i, letter in enumerate("abc"):
        repo.add_run(i + 1, letter * 40, conclusion="failure")
    for i in range(100):
        repo.add_run(1000 + i, display_title="Trial of #5 at " + "d" * 40)

    def fetch(path: str, *, lost: bool = False) -> Any:
        answer = repo.get(path)
        if "runs?" not in path:
            return answer
        runs = answer["workflow_runs"][::-1]
        page = int(path.rpartition("page=")[2])
        found = [] if lost and page == 2 else runs[100 * (page - 1) : 100 * page]
        return {"total_count": len(runs), "workflow_runs": found}

    repo.git("checkout", "-q", "main")
    with pytest.raises(record.RecordError, match="was measured 3 times"):
        record.plan(fetch, 5, repo.head, trial=False)
    with pytest.raises(record.RecordError, match="gave 100 of 103 entries"):
        record.plan(lambda p: fetch(p, lost=True), 5, repo.head, trial=False)


def test_a_list_of_whole_pages_is_read_to_its_end() -> None:
    asked = []

    def fetch(path: str) -> Any:
        asked.append(path)
        return {"total_count": 200, "x": [{}] * (100 if len(asked) < 3 else 0)}

    assert len(record.pages(fetch, "a", "x")) == 200
    assert len(asked) == 3


# ---- attempts -----------------------------------------------------------------------


def test_a_new_pull_request_of_the_same_branch_goes_on_and_a_merged_one_does_not(
    repo: Any,
) -> None:
    for i, letter in enumerate("abc"):
        repo.add_run(i + 1, letter * 40, display_title=f"Measurement of #4 at {letter * 40}")
    old = repo.pull | {"number": 4, "state": "closed"}
    repo.pulls.append(old)
    repo.git("checkout", "-q", "main")
    with pytest.raises(record.RecordError, match="was measured 3 times"):
        record.plan(repo.get, 5, repo.head, trial=False)
    old["merged_at"] = "2026-12-28T00:00:00Z"
    record.plan(repo.get, 5, repo.head, trial=False)


def test_the_branch_is_asked_for_with_its_owner(repo: Any) -> None:
    repo.pull["head"]["label"] = "o:a&state=open#x/y"
    asked: list[str] = []

    def fetch(path: str) -> Any:
        asked.append(path)
        return repo.get(path)

    record.attempts(fetch, 5, {})
    assert asked[1] == "pulls?state=all&head=o%3Aa%26state%3Dopen%23x%2Fy&per_page=100&page=1"


# ---- the artifact -------------------------------------------------------------------


def test_an_older_artifact_does_not_stand_in_for_the_expired_one(repo: Any) -> None:
    ready(repo)
    good = repo.zip
    repo.upload("{}", number=2)
    repo.artifacts[1]["expired"] = True
    repo.zip = good
    with pytest.raises(record.RecordError, match="has expired"):
        repo.verify()


def test_no_download_of_an_artifact_that_is_expired_or_of_another_name(repo: Any) -> None:
    ready(repo)

    def load(_url: str) -> bytes:
        raise AssertionError("downloaded")

    for change, reason in (({"expired": True}, "expired"), ({"name": "x"}, "has no artifact")):
        only = [repo.artifacts[0] | change]
        fetch = changed(repo, "/artifacts?", lambda a, only=only: a | {"artifacts": only})
        with pytest.raises(record.RecordError, match=reason):
            record.verify(fetch, load, 5)


# ---- the connection -----------------------------------------------------------------


class Socket:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def makefile(self, _mode: str) -> io.BytesIO:
        return io.BytesIO(self.data)


def answered(monkeypatch: pytest.MonkeyPatch, head: str, body: bytes) -> None:
    """The real reader of Python on what came through the connection."""

    def opened(*_: Any, **__: Any) -> http.client.HTTPResponse:
        response = http.client.HTTPResponse(Socket(f"{head}\r\n\r\n".encode() + body))  # type: ignore[arg-type]
        response.begin()
        return response

    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(urllib.request, "urlopen", opened)


@pytest.mark.parametrize("cut", [0, 1, 10, 30])
@pytest.mark.parametrize("chunked", [False, True])
def test_a_connection_that_ends_early_gives_no_answer(
    monkeypatch: pytest.MonkeyPatch, cut: int, chunked: bool
) -> None:
    body = json.dumps({"total_count": 1, "jobs": [{"name": "x"}]}).encode()
    head = "HTTP/1.1 200 OK\r\n"
    if chunked:
        head += "Transfer-Encoding: chunked"
        part = f"{len(body):x}\r\n".encode() + body[:cut]
    else:
        head += f"Content-Length: {len(body)}"
        part = body[:cut]
    answered(monkeypatch, head, part)
    with pytest.raises(record.RecordError, match=r"no whole answer|is not JSON"):
        record.get("actions/runs/1/jobs")
    answered(monkeypatch, f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}", body)
    assert record.get("actions/runs/1/jobs")["total_count"] == 1


def test_an_answer_over_the_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(record, "MAX_BYTES", 10)
    for size, fine in ((10, True), (11, False)):
        answered(monkeypatch, f"HTTP/1.1 200 OK\r\nContent-Length: {size}", b"1" * size)
        if fine:
            assert record.download("https://api.github.com/x") == b"1" * size
        else:
            with pytest.raises(record.RecordError, match="larger than"):
                record.download("https://api.github.com/x")


# ---- the calculation ----------------------------------------------------------------


@pytest.mark.parametrize("where", ["branch", "main"])
def test_the_history_of_runs_is_a_part_of_the_calculation(repo: Any, where: str) -> None:
    path = "packages/hacore/src/hacore/run_history.py"
    assert (Path(__file__).parents[2] / path).exists()
    criteria = record.tomllib.loads(record.CRITERIA.read_text(encoding="utf-8"))
    assert path in criteria["paths"]
    repo.recorded()
    (repo.commit if where == "branch" else repo.on_main)({path: "new\n"})
    repo.merge()
    with pytest.raises(record.RecordError, match=r"run_history\.py changed since"):
        repo.verify()
