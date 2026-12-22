"""Independent negative tests: the maintainer's review keeps the model's verdict (PR #306).

Written by a session other than the author of PR #306 (MOST 1.5.0, 17.11), without the
author's tests or helpers. Every case starts from the requirement and drives ``main()``
against a fake GitHub API and a fake model:

* a review by the maintainer keeps only the verdict of the model on the current head:
  the newest finished run of the job ``ai-review`` of the workflow file ``ai-review.yml``
  of this repository, made by GitHub Actions, with the counts annotation of a model
  answer, and only ``success`` or ``failure``,
* with ``risk-ack`` or ``review-skip`` (the approval can change the result, ADR 120, 121),
  without such a run, or when anything cannot be read, the model reviews again,
* a kept verdict is never greener than the run it keeps,
* a verdict of another commit, of another workflow (S229-3), of another app, of a run
  that is cancelled, still running or passed without the model is never kept,
* a review by anyone else, and every other event, behaves as before.

Gaps are ``xfail(strict=True, raises=...)`` with the finding ID ``N306-n`` (ADR 120
point 4, ADR 121 point 2): the author of the fix removes the marker in the commit of the
fix and changes nothing else in the test (N306-1..3 were fixed in #306, no marker is
left). ``mutate_ai_review_keep_verdict.py`` next to
this file is the mutation check.
"""

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("neg306_ai_review", SCRIPTS / "ai_review.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ai = _load()

REPO = "o/r"
HEAD = "c" * 40
OLD = "d" * 40
MD = "xomtra-admin"
WORKFLOW = ".github/workflows/ai-review.yml"
WORKFLOW_REF = f"{REPO}/{WORKFLOW}@refs/pull/7/merge"
OWN_RUN = 900  # GITHUB_RUN_ID of the job under test
KEPT = "the verdict of run"

ANSWER: dict[str, Any] = {
    "summary": "s",
    "verdict": "approve",
    "findings": [],
    "to_verify": [],
    "definition_of_done": [],
    "security_checklist": [],
}

HIGH = {
    "severity": "high",
    "category": "security",
    "finding_class": "integrity",
    "file": "app/x.py",
    "line": 3,
    "title": "t",
    "detail": "d",
}


def check(
    run_id: int,
    conclusion: str | None = "success",
    at: str | None = "2026-12-10T10:00:00Z",
    *,
    status: str = "completed",
    slug: str = "github-actions",
    url_run: int | None = None,
) -> dict[str, Any]:
    """A check run ``ai-review``; its Actions run id is ``url_run`` (default: the same)."""
    return {
        "id": run_id,
        "name": "ai-review",
        "status": status,
        "conclusion": conclusion,
        "started_at": at,
        "completed_at": at if status == "completed" else None,
        "app": {"slug": slug},
        "details_url": f"https://github.com/{REPO}/actions/runs/{url_run or run_id}/job/1",
    }


def counts(high: int = 0, medium: int = 0, low: int = 0) -> list[dict[str, Any]]:
    """The annotation a run leaves when the model answered."""
    return [
        {
            "title": "xomtra-review-state",
            "message": f"high={high} medium={medium} low={low}",
            "annotation_level": "notice",
        }
    ]


def actions_run(path: str = WORKFLOW, number: int = 7, base: str = "main") -> dict[str, Any]:
    return {
        "path": path,
        "event": "pull_request",
        "head_sha": HEAD,
        "pull_requests": [{"number": number, "base": {"ref": base}, "head": {"sha": HEAD}}],
        "created_at": "2026-12-01T09:00:00Z",
        "head_branch": "feature",
    }


class UnexpectedCallError(RuntimeError):
    """A call the fake API does not know: never an AssertionError, so neither a strict
    xfail nor the mutation check can take a broken fake for the requirement."""


def with_key(notes: Any, pull: dict[str, Any]) -> Any:
    """The counts of a run with the key of its verdict (ADR 134 point 2E), given for the
    pull request as it is: each test then breaks only what it names. The key itself:
    test_ai_review_verdict_key.py."""
    if not isinstance(notes, list):
        return notes
    key = ai.verdict_key(pull, "+x\n")
    return [
        {**n, "message": f"{n['message']} {key}"}
        if isinstance(n, dict) and isinstance(n.get("message"), str)
        else n
        for n in notes
    ]


class Api:
    """A fake repository: PR 7 with ``head``; check runs per commit sha."""

    def __init__(self, **kw: Any) -> None:
        self.head: str = kw.get("head", HEAD)
        self.base: str = kw.get("base", "main")
        self.labels: list[str] = kw.get("labels", [])
        self.checks: dict[str, list[dict[str, Any]]] = kw.get("checks", {})
        self.notes: dict[int, Any] = kw.get("notes", {})
        self.runs: dict[int, Any] = kw.get("runs", {})
        self.jobs: dict[int, Any] = kw.get("jobs", {})
        self.files: list[dict[str, Any]] = kw.get("files", [])  # the files of PR 7
        self.broken: dict[str, BaseException] = kw.get("broken", {})
        self.listing: Any = kw.get("listing")  # junk for the list of check runs
        self.findings: list[Any] = kw.get("findings", [])
        self.calls: list[str] = []
        self.model_calls = 0

    def __call__(  # noqa: PLR0911, PLR0912 - one branch per endpoint
        self, method: str, path: str, body: Any = None, accept: str | None = None
    ) -> Any:
        self.calls.append(path)
        for part, err in self.broken.items():
            if part in path:
                raise err
        if accept and "diff" in accept:
            return "+x\n"
        if method in ("POST", "PATCH"):
            return None
        if "/check-runs?" in path:
            sha = path.split("/commits/")[1].split("/", 1)[0]
            if self.listing is not None:
                return self.listing
            runs = self.checks.get(sha, [])
            return {"total_count": len(runs), "check_runs": runs}
        if "/annotations" in path:
            run_id = int(path.split("/check-runs/")[1].split("/", 1)[0])
            return with_key(self.notes.get(run_id, []), self.pull())
        if "/actions/runs/" in path and "/jobs?" in path:  # a job's id is its check run's id
            run_id = int(path.split("/actions/runs/")[1].split("/", 1)[0])
            return {"jobs": self.jobs.get(run_id, [{"id": run_id, "name": "ai-review"}])}
        if "/pulls?" in path:  # no other pull request of the branch
            return []
        if "/actions/runs/" in path:
            run_id = int(path.rsplit("/", 1)[1])
            return self.runs[run_id] if run_id in self.runs else actions_run()
        if path.endswith("/pulls/7"):
            return self.pull()
        if "/pulls/7/files?" in path:
            return self.files if "page=1" in path else []
        # comments, events, reviews, commits: nothing there
        if "page=" in path:
            return []
        raise UnexpectedCallError(f"unexpected call {method} {path}")

    def pull(self) -> dict[str, Any]:
        return {
            "title": "t",
            "body": "",
            "labels": [{"name": n} for n in self.labels],
            "head": {"sha": self.head, "ref": "feature", "label": "o:feature"},
            "created_at": "2026-12-01T09:00:00Z",
            "base": {"ref": self.base},
            "user": {"login": "xomtra-bot"},
        }


def drive(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    api: Api,
    *,
    who: str = MD,
    event: str = "pull_request_review",
    event_head: str | None = None,
    workflow_ref: str | None = WORKFLOW_REF,
) -> tuple[int, str]:
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("PR_NUMBER", "7")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("GITHUB_RUN_ID", str(OWN_RUN))
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    for name in ("GITHUB_STEP_SUMMARY", "XOMTRA_REVIEW_OFF"):
        monkeypatch.delenv(name, raising=False)
    if workflow_ref is None:
        monkeypatch.delenv("GITHUB_WORKFLOW_REF", raising=False)
    else:
        monkeypatch.setenv("GITHUB_WORKFLOW_REF", workflow_ref)
    payload = {
        "review": {"user": {"login": who}, "commit_id": event_head or api.head},
        "pull_request": {"number": 7, "head": {"sha": event_head or api.head}},
    }
    where = tmp_path / "event.json"
    where.write_text(json.dumps(payload))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(where))

    def fake_review(_text: str) -> dict[str, Any]:
        api.model_calls += 1
        answer = ai.parse(json.dumps({**ANSWER, "findings": api.findings}))
        return {**answer, "model": "fake", "tokens": (1, 1)}

    monkeypatch.setattr(ai, "github", api)
    # These tests count reviews, not their readers (ADR 143): test_ai_review_verdict_key.py.
    monkeypatch.setattr(ai, "reviews", lambda pr, diff, _n: fake_review(ai.prompt(pr, diff)))
    status = ai.main()
    return status, capsys.readouterr().out


def green(**kw: Any) -> Api:
    """A finished green review of the head by the model; kw breaks one part. The model
    would now find a high finding: a kept verdict passes, a new review fails."""
    base: dict[str, Any] = {
        "checks": {HEAD: [check(1)]},
        "notes": {1: counts()},
        "findings": [HIGH],
    }
    return Api(**{**base, **kw})


def reviewed_again(api: Api, status: int, out: str) -> bool:
    """The model reviewed (its high finding fails the check) and nothing was kept."""
    return api.model_calls == 1 and status == 1 and KEPT not in out


# --- 1. the allowed case works (else the forbidden cases prove nothing) ------------------


def test_the_maintainers_review_keeps_a_green_verdict_of_the_model(
    monkeypatch, capsys, tmp_path
) -> None:
    api = green()
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model_calls) == (0, 0)
    assert f"{KEPT} 1 stands" in out


def test_a_kept_red_verdict_stays_red(monkeypatch, capsys, tmp_path) -> None:
    # The model would now find nothing: a red verdict is never turned green by approval.
    api = green(checks={HEAD: [check(1, "failure")]}, notes={1: counts(high=1)}, findings=[])
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model_calls) == (1, 0)
    assert f"{KEPT} 1 stands" in out


def test_the_running_job_itself_is_not_the_newest_run(monkeypatch, capsys, tmp_path) -> None:
    # The job's own check run (in progress) is skipped, the finished one before it counts.
    own = check(2, None, "2026-12-10T11:00:00Z", status="in_progress", url_run=OWN_RUN)
    api = green(checks={HEAD: [check(1), own]})
    status, _ = drive(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model_calls) == (0, 0)


@pytest.mark.parametrize("other", [9001, 1900, 90, 9000])
def test_a_run_whose_id_contains_the_jobs_id_still_counts(
    monkeypatch, capsys, tmp_path, other
) -> None:
    # The job's own run is excluded by its id; another run whose id contains it (job 900)
    # is not the job: its newer red verdict is found and stands.
    own = check(3, None, "2026-12-10T12:00:00Z", status="in_progress", url_run=OWN_RUN)
    newer_red = check(2, "failure", "2026-12-10T11:00:00Z", url_run=other)
    api = green(
        checks={HEAD: [check(1), newer_red, own]},
        notes={1: counts(), 2: counts(high=1)},
        jobs={other: [{"id": 2, "name": "ai-review"}]},  # check run 2 is a job of run `other`
        findings=[],
    )
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model_calls) == (1, 0)
    assert f"{KEPT} 2 stands" in out


# --- 2. a run of another workflow, app, repository or fork (S229-3) ----------------------


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/forged.yml",  # a job named ai-review in a workflow the PR adds
        ".github/workflows/ai-review.yml.bak",
        ".github/workflows/AI-review.yml",
        "x/.github/workflows/ai-review.yml",
        ".github/workflows/ai-review.yaml",
        "dynamic/github-code-scanning/codeql",
        "",
        None,
    ],
)
def test_a_run_of_another_workflow_file_is_never_kept(monkeypatch, capsys, tmp_path, path) -> None:
    api = green(runs={1: {**actions_run(), "path": path}})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


@pytest.mark.parametrize(
    "ref",
    [
        None,  # unknown own workflow: nothing can match
        "",
        "@refs/pull/7/merge",
        f"evil/r/{WORKFLOW}@refs/heads/main",  # the same file of another repository
        f"{REPO}/.github/workflows/forged.yml@refs/pull/7/merge",
    ],
)
def test_without_a_matching_own_workflow_nothing_is_kept(
    monkeypatch, capsys, tmp_path, ref
) -> None:
    api = green()
    status, out = drive(monkeypatch, capsys, tmp_path, api, workflow_ref=ref)
    assert reviewed_again(api, status, out)


@pytest.mark.parametrize("slug", ["other-app", "github-actions-bot", "", None])
def test_a_check_run_of_another_app_is_never_kept(monkeypatch, capsys, tmp_path, slug) -> None:
    # Any app with checks: write can create a check run named ai-review and point its
    # details_url at a genuine run of the workflow.
    forged = {**check(2, at="2026-12-10T11:00:00Z", url_run=1), "app": {"slug": slug}}
    api = green(checks={HEAD: [forged]}, notes={2: counts()})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


def test_a_newer_forged_run_of_another_app_does_not_hide_the_real_one(
    monkeypatch, capsys, tmp_path
) -> None:
    # The forged run is ignored, not counted as the newest: the real red verdict stands.
    forged = {**check(2, at="2026-12-10T12:00:00Z"), "app": {"slug": "other-app"}}
    api = green(
        checks={HEAD: [check(1, "failure"), forged]}, notes={1: counts(high=1), 2: counts()}
    )
    status, _ = drive(monkeypatch, capsys, tmp_path, api)
    assert status == 1


@pytest.mark.parametrize(
    "jobs",
    [
        [{"id": 1, "name": "ai-review"}],  # the run's real job, not this check run
        [],
        [{"id": 2, "name": "pr-rules"}],  # the id of a job with another name
        [{"id": 2, "name": "AI-review"}],
        [{"id": 2, "name": None}],
        [{"id": "2", "name": "ai-review"}],  # the id as text
    ],
)
def test_a_check_run_that_is_no_job_of_its_actions_run_is_never_kept(
    monkeypatch, capsys, tmp_path, jobs
) -> None:
    # A check run made through the API (by the github-actions app itself, e.g. with the
    # job token of another workflow) points its details_url at a genuine run of
    # ai-review.yml of this PR: only the job ai-review of that run is its verdict.
    forged = check(2, at="2026-12-10T11:00:00Z", url_run=1)
    api = green(
        checks={HEAD: [check(1, "failure"), forged]},
        notes={1: counts(1), 2: counts()},
        jobs={1: jobs},
        findings=[HIGH],
    )
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


@pytest.mark.parametrize("junk", [{"jobs": "x"}, {}, [], None, {"jobs": [None]}])
def test_an_unreadable_list_of_jobs_reviews_again(monkeypatch, capsys, tmp_path, junk) -> None:
    api = green()
    real = Api.__call__

    def fake(self: Api, method: str, path: str, body: Any = None, accept: Any = None) -> Any:
        if "/jobs?" in path:
            self.calls.append(path)
            return junk
        return real(self, method, path, body, accept)

    monkeypatch.setattr(Api, "__call__", fake)
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "https://github.com/o/r/pull/7/checks",
        "https://example.com/actions/runs/x/job/1",
    ],
)
def test_a_run_without_an_actions_run_is_never_kept(monkeypatch, capsys, tmp_path, url) -> None:
    api = green(checks={HEAD: [{**check(1), "details_url": url}]})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


# --- 3. a run of another commit, or an old green after a new push ------------------------


def test_a_green_verdict_of_an_older_commit_is_never_kept(monkeypatch, capsys, tmp_path) -> None:
    # A new push: the head has no review yet; the green of the previous head stays there.
    api = green(checks={OLD: [check(1)]})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)
    assert not any(f"/commits/{OLD}/" in c for c in api.calls)


def test_the_head_moved_during_the_run_fails(monkeypatch, capsys, tmp_path) -> None:
    # The event names the old head, the PR has a new one: never a verdict of either.
    api = green(checks={OLD: [check(1)], HEAD: [check(1)]})
    status, out = drive(monkeypatch, capsys, tmp_path, api, event_head=OLD)
    assert status == 1
    assert api.model_calls == 0
    assert KEPT not in out


# --- 4. a cancelled, unfinished or skipped run, or a verdict without a model answer ------


@pytest.mark.parametrize(
    ("conclusion", "status"),
    [
        ("cancelled", "completed"),
        ("skipped", "completed"),
        ("neutral", "completed"),
        ("timed_out", "completed"),
        ("action_required", "completed"),
        ("stale", "completed"),
        ("startup_failure", "completed"),
        (None, "completed"),
        (None, "in_progress"),
        (None, "queued"),
        (None, "waiting"),
        ("success", "in_progress"),  # a status that contradicts itself
    ],
)
def test_only_a_finished_success_or_failure_is_kept(
    monkeypatch, capsys, tmp_path, conclusion, status
) -> None:
    api = green(checks={HEAD: [check(1, conclusion, status=status)]})
    result, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, result, out)


@pytest.mark.parametrize(
    "notes",
    [
        [],  # passed during an outage of the API, or skipped by the maintainer
        [{"title": "xomtra-review-state", "message": "high=? medium=0 low=0"}],
        [{"title": "Xomtra-Review-State", "message": "high=0 medium=0 low=0"}],
        [{"title": "xomtra-review-state ", "message": "high=0 medium=0 low=0"}],
        [{"title": None, "message": "high=0 medium=0 low=0"}],
        [{"title": "AI review did not run", "message": "high=0 medium=0 low=0"}],
        [{"title": "xomtra-review-state", "message": None}],
        [{"title": "xomtra-review-state", "message": "high=0 medium=0"}],
    ],
)
def test_a_green_run_without_the_counts_of_a_model_answer_is_not_kept(
    monkeypatch, capsys, tmp_path, notes
) -> None:
    api = green(notes={1: notes})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


def test_the_newest_run_decides_even_without_a_model_answer(monkeypatch, capsys, tmp_path) -> None:
    # An older green with counts, then a pass in an outage (or a foreign review that kept
    # a verdict): the newest has no counts, so the model reviews; never the older green.
    api = green(
        checks={HEAD: [check(1, at="2026-12-10T10:00:00Z"), check(2, at="2026-12-10T11:00:00Z")]},
        notes={1: counts(), 2: []},
    )
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


def test_an_older_red_is_not_hidden_by_a_newer_cancelled_run(monkeypatch, capsys, tmp_path) -> None:
    api = green(
        checks={HEAD: [check(1, "failure"), check(2, "cancelled", at="2026-12-10T11:00:00Z")]},
        notes={1: counts(high=1), 2: counts()},
        findings=[HIGH],
    )
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


def test_a_queued_newest_run_without_a_start_time_is_still_the_newest(
    monkeypatch, capsys, tmp_path
) -> None:
    # GitHub documents started_at of a check run as nullable. The run of the label change
    # (e.g. risk-ack removed) is queued: an older green must not be taken for the newest.
    queued = check(2, None, None, status="queued")
    api = green(checks={HEAD: [check(1), queued]})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


# --- 5. labels: where the approval can change the result, the model reviews ---------------


@pytest.mark.parametrize(
    "labels",
    [
        ["risk-ack"],
        ["review-skip"],
        ["RISK-ACK"],
        ["Review-Skip"],
        ["infra", "risk-ack", "security"],
        ["review-skip", "risk-ack"],
    ],
)
def test_with_a_decision_label_nothing_is_kept(monkeypatch, capsys, tmp_path, labels) -> None:
    # The red of the model would now be acknowledged or skipped only after a full check of
    # the decision (label by the maintainer, a line): without it the finding still fails.
    api = green(labels=labels)
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert KEPT not in out
    assert status == 1


@pytest.mark.parametrize("label", ["risk-ack ", "risk_ack", "riskack", "review skip", "ack"])
def test_a_lookalike_label_is_no_decision_either(monkeypatch, capsys, tmp_path, label) -> None:
    # A label that is no decision for the reviewer changes nothing for the kept verdict:
    # the green of the model stands; the lookalike cannot turn a red green.
    api = green(labels=[label])
    status, _ = drive(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model_calls) == (0, 0)
    red = green(labels=[label], checks={HEAD: [check(1, "failure")]}, notes={1: counts(high=1)})
    status, _ = drive(monkeypatch, capsys, tmp_path, red)
    assert status == 1


def test_an_acknowledged_green_is_not_kept_without_the_label(monkeypatch, capsys, tmp_path) -> None:
    # The run was green only because of risk-ack (its counts say high=1). The label is
    # gone now: the green was a decision of the maintainer, not the model's verdict.
    api = green(notes={1: counts(high=1)})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


@pytest.mark.parametrize(
    ("labels", "files"),
    [
        ([], [{"filename": ".github/workflows/ai-review.yml"}]),
        (["security"], [{"filename": ".github/CODEOWNERS"}]),
        ([], [{"filename": "docs/x.md", "previous_filename": ".github/workflows/x.yml"}]),
    ],
)
def test_a_pr_that_changes_github_never_keeps_a_verdict(
    monkeypatch, capsys, tmp_path, labels, files
) -> None:
    # It may change ai-review.yml, whose copy of the PR wrote the counts (ADR 143).
    api = green(labels=labels, files=files)
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


def test_an_unreadable_list_of_files_keeps_nothing(monkeypatch, capsys, tmp_path) -> None:
    api = green(broken={"/pulls/7/files?": RuntimeError("HTTP 502")})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


# --- 6. a run of another pull request with the same head ---------------------------------


@pytest.mark.parametrize(
    "run",
    [
        actions_run(number=8),  # another PR of the same branch, e.g. into another base
        actions_run(base="feature"),  # this PR before its base branch was changed
        {**actions_run(), "pull_requests": []},  # no PR at all
    ],
)
def test_a_verdict_of_another_diff_with_the_same_head_is_not_kept(
    monkeypatch, capsys, tmp_path, run
) -> None:
    api = green(runs={1: run})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


# --- 7. what cannot be read is reviewed again, never green -------------------------------


@pytest.mark.parametrize(
    ("part", "err"),
    [
        ("/check-runs?", RuntimeError("HTTP 500")),
        ("/check-runs?", KeyError("check_runs")),
        ("/actions/runs/", RuntimeError("HTTP 403: Resource not accessible")),
        ("/actions/runs/", ValueError("junk")),
        ("/annotations", RuntimeError("HTTP 404")),
        ("/annotations", TimeoutError()),
    ],
)
def test_an_unreadable_record_reviews_again(monkeypatch, capsys, tmp_path, part, err) -> None:
    api = green(broken={part: err})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


@pytest.mark.parametrize(
    ("field", "junk"),
    [
        ("listing", "junk"),
        ("listing", {"check_runs": "junk"}),
        ("listing", {"check_runs": [None]}),
        ("notes", {1: {"message": "high=0 medium=0 low=0", "title": "xomtra-review-state"}}),
        ("notes", {1: "xomtra-review-state high=0 medium=0 low=0"}),
        ("notes", {1: [None]}),
        ("runs", {1: []}),
        ("runs", {1: {"path": ["x"]}}),
        ("runs", {1: None}),
    ],
)
def test_junk_from_the_api_reviews_again(monkeypatch, capsys, tmp_path, field, junk) -> None:
    api = green(**{field: junk})
    status, out = drive(monkeypatch, capsys, tmp_path, api)
    assert reviewed_again(api, status, out)


# --- 8. other reviewers and other events are unchanged ------------------------------------


@pytest.mark.parametrize("who", ["someone", "xomtra-bot", "xomtra-admin-x", "renovate[bot]"])
def test_a_review_by_another_account_never_calls_the_model(
    monkeypatch, capsys, tmp_path, who
) -> None:
    api = green(checks={HEAD: [check(1, "failure")]}, notes={1: counts(high=1)}, findings=[])
    status, _ = drive(monkeypatch, capsys, tmp_path, api, who=who)
    assert (status, api.model_calls) == (1, 0)


@pytest.mark.parametrize("who", ["someone", "xomtra-bot"])
def test_a_review_by_another_account_with_a_decision_label_keeps_red(
    monkeypatch, capsys, tmp_path, who
) -> None:
    # risk-ack / review-skip make the maintainer's review run the model; never anyone's.
    api = green(
        labels=["risk-ack"], checks={HEAD: [check(1, "failure")]}, notes={1: counts(high=1)}
    )
    status, _ = drive(monkeypatch, capsys, tmp_path, api, who=who)
    assert (status, api.model_calls) == (1, 0)


def test_the_maintainers_login_in_another_case_is_the_maintainer(
    monkeypatch, capsys, tmp_path
) -> None:
    api = green()
    status, _ = drive(monkeypatch, capsys, tmp_path, api, who="Xomtra-Admin")
    assert (status, api.model_calls) == (0, 0)


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target", "workflow_dispatch"])
def test_other_events_always_call_the_model(monkeypatch, capsys, tmp_path, event) -> None:
    api = green()
    status, out = drive(monkeypatch, capsys, tmp_path, api, event=event)
    assert reviewed_again(api, status, out)


def test_the_maintainers_review_with_the_review_off_passes_an_ordinary_pr(
    monkeypatch, capsys, tmp_path
) -> None:
    # Turned off on purpose on an ordinary PR: only the PR and its files are read (is it
    # strict? ADR 134 point 7B), no verdict is kept and the model is not called.
    api = green(
        checks={HEAD: [check(1, "failure")]},
        notes={1: counts(high=1)},
        files=[{"filename": "docs/a.md"}],
    )
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("PR_NUMBER", "7")
    monkeypatch.setenv("XOMTRA_REVIEW_OFF", "true")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(ai, "github", api)
    assert ai.main() == 0
    assert api.model_calls == 0
    assert all(p.endswith("/pulls/7") or "/pulls/7/files?" in p for p in api.calls)


# --- 9. the workflow gives the job what it reads, and nothing more ------------------------


def test_the_job_token_has_exactly_the_scopes_it_needs() -> None:
    # actions: read is the one scope #306 adds; nothing else changes, nothing at the top.
    text = (SCRIPTS.parent / ".github" / "workflows" / "ai-review.yml").read_text()
    workflow = yaml.safe_load(text)
    assert workflow["permissions"] == {}
    assert workflow["jobs"]["ai-review"]["permissions"] == {
        "contents": "read",
        "pull-requests": "write",
        "issues": "read",
        "checks": "read",
        "actions": "read",
    }
