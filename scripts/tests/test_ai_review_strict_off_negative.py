"""Independent negative tests of ADR 134 point 7B (PR #330): fail-closed review.

Written by a session other than the author of PR #330 (ADR 104 point 3), from ADR 134
point 7B and MOST 6.4, without the author's tests or helpers. Every case drives
``main()`` of ``scripts/ai_review.py`` against a fake GitHub API and a fake model.

Requirements under test:

* ``XOMTRA_REVIEW_OFF=true`` has no effect on a strict PR (label ``security``, or it
  changes ``.github/``, ``scripts/`` or a security path, or its files cannot be read):
  the model reviews as usual and an outage of the API fails the check; only a valid
  ``review-skip`` of the maintainer for that one PR (label and line by the maintainer,
  approval of the head 24 hours old) passes without the model. On an ordinary PR the
  switch passes with a notice. A PR that cannot be read fails.
* A review by another account never calls the model (nobody outside can spend the
  budget) and keeps a verdict only when the newest run on the head was a full review by
  the model of this workflow for this PR (counts annotation agreeing with the
  conclusion) and the PR is not strict; otherwise the check fails.

A gap is ``xfail(strict=True, raises=AssertionError)`` with the finding ID ``N330-n``;
the author of the fix removes the marker in the commit of the fix.
"""

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("neg330_ai_review", SCRIPTS / "ai_review.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ai = _load()

REPO = "acme/widget"
NUMBER = 41
HEAD = "a" * 40
OLD = "b" * 40
OWNER = "xomtra-admin"
WORKFLOW = ".github/workflows/ai-review.yml"
OWN_RUN = 5000
ORDINARY = [{"filename": "app/views.py"}]
MCP = "services/mcp-server/src/xomtra_mcp/"

HIGH = {
    "severity": "high",
    "category": "security",
    "finding_class": "authorization",
    "file": "app/views.py",
    "line": 1,
    "title": "t",
    "detail": "d",
}


class Overloaded(Exception):  # noqa: N818 - the shape of an API error of the SDK
    status_code = 529


class UnexpectedCallError(RuntimeError):
    """A call the fake API does not know (never an AssertionError)."""


def ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def check_run(
    cid: int,
    conclusion: str | None = "success",
    *,
    status: str = "completed",
    at: str = "2026-12-20T10:00:00Z",
    actions_run: int | None = None,
) -> dict[str, Any]:
    return {
        "id": cid,
        "name": "ai-review",
        "status": status,
        "conclusion": conclusion,
        "started_at": at,
        "app": {"slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/{actions_run or cid}/job/{cid}",
    }


def state(high: int = 0) -> list[dict[str, Any]]:
    return [{"title": "xomtra-review-state", "message": f"high={high} medium=0 low=0"}]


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


class Fake:
    def __init__(self, **kw: Any) -> None:
        self.labels: list[str] = kw.get("labels", [])
        self.files: list[dict[str, Any]] = kw.get("files", ORDINARY)
        self.many_files: bool = kw.get("many_files", False)
        self.checks: list[dict[str, Any]] = kw.get("checks", [])
        self.notes: dict[int, Any] = kw.get("notes", {})
        self.runs: dict[int, Any] = kw.get("runs", {})
        self.jobs: dict[int, Any] = kw.get("jobs", {})
        self.events: list[dict[str, Any]] = kw.get("events", [])
        self.comments: list[dict[str, Any]] = kw.get("comments", [])
        self.reviews: list[dict[str, Any]] = kw.get("reviews", [])
        self.broken: tuple[str, ...] = kw.get("broken", ())
        self.findings: list[dict[str, Any]] = kw.get("findings", [HIGH])
        self.outage: bool = kw.get("outage", False)
        self.model = 0
        self.writes: list[str] = []

    def __call__(  # noqa: PLR0911, PLR0912 - one branch per endpoint
        self, method: str, path: str, body: Any = None, accept: str | None = None
    ) -> Any:
        for part in self.broken:
            if part in path:
                raise OSError(f"broken {part}")
        if method in ("POST", "PATCH"):
            self.writes.append(path)
            return None
        if accept and "diff" in accept:
            return "+x\n"
        page = int(path.rsplit("page=", 1)[1]) if "page=" in path else 1
        if path == f"/repos/{REPO}/pulls/{NUMBER}":
            return self.pull()
        if f"/pulls/{NUMBER}/files?" in path:
            if self.many_files:
                return [{"filename": f"app/f{page}_{i}.py"} for i in range(100)]
            return self.files if page == 1 else []
        if "/check-runs?" in path:
            sha = path.split("/commits/")[1].split("/", 1)[0]
            runs = self.checks if sha == HEAD else []
            return {"total_count": len(runs), "check_runs": runs}
        if "/annotations" in path:
            cid = int(path.split("/check-runs/")[1].split("/", 1)[0])
            return with_key(self.notes.get(cid, []), self.pull()) if page == 1 else []
        if "/actions/runs/" in path and "/jobs" in path:
            rid = int(path.split("/actions/runs/")[1].split("/", 1)[0])
            return {"jobs": self.jobs.get(rid, [{"id": rid, "name": "ai-review"}])}
        if "/pulls?" in path:  # no other pull request of the branch
            return []
        if "/actions/runs/" in path:
            rid = int(path.rsplit("/", 1)[1])
            return self.runs.get(rid, this_workflow())
        if f"/issues/{NUMBER}/events?" in path:
            return self.events if page == 1 else []
        if f"/issues/{NUMBER}/comments?" in path:
            return self.comments if page == 1 else []
        if f"/pulls/{NUMBER}/reviews?" in path:
            return self.reviews if page == 1 else []
        if "page=" in path:  # monthly events, commits of the PR: nothing there
            return []
        raise UnexpectedCallError(f"{method} {path}")

    def pull(self) -> dict[str, Any]:
        return {
            "title": "t",
            "body": "",
            "labels": [{"name": n} for n in self.labels],
            "head": {"sha": HEAD, "ref": "feature", "label": "o:feature"},
            "created_at": "2026-12-01T09:00:00Z",
            "base": {"ref": "main"},
            "user": {"login": "xomtra-bot"},
        }


def this_workflow(number: int = NUMBER, base: str = "main", path: str = WORKFLOW) -> dict:
    return {
        "path": path,
        "event": "pull_request",
        "head_sha": HEAD,
        "pull_requests": [{"number": number, "base": {"ref": base}, "head": {"sha": HEAD}}],
        "created_at": "2026-12-01T09:00:00Z",
        "head_branch": "feature",
    }


def drive(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    api: Fake,
    *,
    off: str | None = None,
    event: str = "pull_request",
    reviewer: str = "stranger",
) -> tuple[int, str]:
    env = {
        "GITHUB_REPOSITORY": REPO,
        "PR_NUMBER": str(NUMBER),
        "ANTHROPIC_API_KEY": "k",
        "GITHUB_RUN_ID": str(OWN_RUN),
        "GITHUB_EVENT_NAME": event,
        "GITHUB_WORKFLOW_REF": f"{REPO}/{WORKFLOW}@refs/pull/{NUMBER}/merge",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    if off is None:
        monkeypatch.delenv("XOMTRA_REVIEW_OFF", raising=False)
    else:
        monkeypatch.setenv("XOMTRA_REVIEW_OFF", off)
    payload: dict[str, Any] = {"pull_request": {"number": NUMBER, "head": {"sha": HEAD}}}
    if event == "pull_request_review":
        payload["review"] = {"user": {"login": reviewer}, "commit_id": HEAD}
    where = tmp_path / "event.json"
    where.write_text(json.dumps(payload))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(where))

    def fake_review(_text: str) -> dict[str, Any]:
        api.model += 1
        if api.outage:
            raise Overloaded("overloaded")
        answer = {
            "summary": "s",
            "verdict": "approve",
            "findings": api.findings,
            "to_verify": [],
            "definition_of_done": [],
            "security_checklist": [],
        }
        return {**ai.parse(json.dumps(answer)), "model": "fake", "tokens": (1, 1)}

    monkeypatch.setattr(ai, "github", api)
    # These tests count reviews, not their readers (ADR 143): test_ai_review_verdict_key.py.
    monkeypatch.setattr(ai, "reviews", lambda pr, diff, _n: fake_review(ai.prompt(pr, diff)))
    status = ai.main()
    return status, capsys.readouterr().out


STRICT_CASES = {
    "label": {"labels": ["security"]},
    "label-upper": {"labels": ["SECURITY"]},
    "label-mixed": {"labels": ["docs", "Security"]},
    "workflow": {"files": [{"filename": ".github/workflows/ci.yml"}]},
    "codeowners": {"files": [{"filename": ".github/CODEOWNERS"}]},
    "script": {"files": [{"filename": "scripts/ai_review.py"}]},
    "renamed-out-of-github": {
        "files": [{"filename": "tmp/ai-review.yml", "previous_filename": WORKFLOW}]
    },
    "security-path": {"files": [*ORDINARY, {"filename": f"{MCP}tokens.py"}]},
    "caddy": {"files": [{"filename": "deploy/caddy/Caddyfile"}]},
    "files-unreadable": {"broken": (f"/pulls/{NUMBER}/files",)},
    "over-3000-files": {"many_files": True},
}

# Only these keep no verdict (ADR 143): the pull request may have written it itself.
UNKEPT = ("workflow", "codeowners", "renamed-out-of-github", "files-unreadable", "over-3000-files")


# --- 1. XOMTRA_REVIEW_OFF ----------------------------------------------------------------


def test_switch_passes_an_ordinary_pr_with_a_notice(monkeypatch, capsys, tmp_path) -> None:
    api = Fake()
    status, out = drive(monkeypatch, capsys, tmp_path, api, off="true")
    assert (status, api.model) == (0, 0)
    assert "XOMTRA_REVIEW_OFF" in out


@pytest.mark.parametrize("case", list(STRICT_CASES))
@pytest.mark.parametrize("value", ["true", "TRUE", " True\n"])
def test_switch_never_passes_a_strict_pr(monkeypatch, capsys, tmp_path, case, value) -> None:
    # The model reviews as usual; its high finding fails the check.
    api = Fake(**STRICT_CASES[case])
    status, out = drive(monkeypatch, capsys, tmp_path, api, off=value)
    assert (status, api.model) == (1, 1)
    assert "::error::" in out


@pytest.mark.parametrize("case", ["label", "script", "files-unreadable"])
def test_on_a_strict_pr_the_switch_is_a_normal_review(monkeypatch, capsys, tmp_path, case) -> None:
    # Control: a clean answer of the model passes; nothing was skipped.
    api = Fake(**STRICT_CASES[case], findings=[])
    status, out = drive(monkeypatch, capsys, tmp_path, api, off="true")
    assert (status, api.model) == (0, 1)
    assert ai.OFF_NOTICE not in out


@pytest.mark.parametrize("case", ["label", "workflow", "files-unreadable"])
def test_an_outage_with_the_switch_fails_a_strict_pr(monkeypatch, capsys, tmp_path, case) -> None:
    api = Fake(**STRICT_CASES[case], outage=True)
    status, _ = drive(monkeypatch, capsys, tmp_path, api, off="true")
    assert (status, api.model) == (1, 1)


def test_an_outage_without_the_switch_passes_an_ordinary_pr(monkeypatch, capsys, tmp_path) -> None:
    # Control of the fake outage: ADR 105 lets an ordinary PR pass with a warning.
    api = Fake(outage=True)
    status, _ = drive(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model) == (0, 1)


def test_switch_fails_when_the_pr_cannot_be_read(monkeypatch, capsys, tmp_path) -> None:
    # Nothing known about the PR: it may be strict, so the switch cannot pass it.
    api = Fake(broken=(f"/pulls/{NUMBER}",))
    status, _ = drive(monkeypatch, capsys, tmp_path, api, off="true")
    assert (status, api.model) == (1, 0)


@pytest.mark.parametrize("value", ["1", "yes", "on", "false", ""])
def test_other_values_are_no_switch_and_the_model_reviews(
    monkeypatch, capsys, tmp_path, value
) -> None:
    api = Fake()
    status, _ = drive(monkeypatch, capsys, tmp_path, api, off=value)
    assert api.model == 1
    assert status == 1  # the fake model reports a high finding


def test_switch_ignores_a_review_by_another_account_on_a_strict_pr(
    monkeypatch, capsys, tmp_path
) -> None:
    # A finished green full run exists, but the switch path decides first and fails.
    api = Fake(**STRICT_CASES["workflow"], checks=[check_run(1)], notes={1: state()})
    status, _ = drive(monkeypatch, capsys, tmp_path, api, off="true", event="pull_request_review")
    assert (status, api.model) == (1, 0)


def test_switch_ignores_the_maintainers_review_on_a_strict_pr(
    monkeypatch, capsys, tmp_path
) -> None:
    # The maintainer's review on a strict PR reviews again; the switch does not pass it.
    api = Fake(**STRICT_CASES["workflow"], checks=[check_run(1)], notes={1: state()})
    status, _ = drive(
        monkeypatch,
        capsys,
        tmp_path,
        api,
        off="true",
        event="pull_request_review",
        reviewer=OWNER,
    )
    assert (status, api.model) == (1, 1)


def test_switch_never_passes_a_strict_pr_with_risk_ack(monkeypatch, capsys, tmp_path) -> None:
    api = Fake(
        labels=["security", "risk-ack"],
        events=[label_event("risk-ack", OWNER)],
    )
    status, _ = drive(monkeypatch, capsys, tmp_path, api, off="true")
    assert (status, api.model) == (1, 1)


# --- 2. review-skip: the only way past the switch on a strict PR -------------------------


def label_event(name: str, actor: str, eid: int = 1) -> dict[str, Any]:
    return {
        "id": eid,
        "event": "labeled",
        "label": {"name": name},
        "actor": {"login": actor},
        "created_at": ago(48),
    }


def skip_comment(sha: str = HEAD, user: str = OWNER, edited: bool = False) -> dict[str, Any]:
    made = ago(47)
    return {
        "id": 9,
        "user": {"login": user},
        "body": f"/review-skip {sha} API outage, checklist done",
        "created_at": made,
        "updated_at": ago(1) if edited else made,
    }


def approval(hours: float, sha: str = HEAD, user: str = OWNER) -> dict[str, Any]:
    return {
        "user": {"login": user},
        "commit_id": sha,
        "state": "APPROVED",
        "submitted_at": ago(hours),
    }


def skip_api(**kw: Any) -> Fake:
    base: dict[str, Any] = {
        "labels": ["security", "review-skip"],
        "events": [label_event("review-skip", OWNER)],
        "comments": [skip_comment()],
        "reviews": [approval(30)],
    }
    return Fake(**{**base, **kw})


def test_valid_skip_with_an_old_approval_passes_the_switch(monkeypatch, capsys, tmp_path) -> None:
    api = skip_api()
    status, _ = drive(monkeypatch, capsys, tmp_path, api, off="true")
    assert (status, api.model) == (0, 0)


@pytest.mark.parametrize(
    "broken",
    {
        "approval-too-young": {"reviews": [approval(2)]},
        "no-approval": {"reviews": []},
        "approval-of-old-head": {"reviews": [approval(30, sha=OLD)]},
        "approval-by-stranger": {"reviews": [approval(30, user="stranger")]},
        "approval-withdrawn": {
            "reviews": [
                approval(30),
                {"user": {"login": OWNER}, "commit_id": HEAD, "state": "DISMISSED"},
            ]
        },
        "label-by-stranger": {"events": [label_event("review-skip", "stranger")]},
        "label-readded-by-stranger": {
            "events": [
                label_event("review-skip", OWNER, 1),
                label_event("review-skip", "stranger", 2),
            ]
        },
        "line-by-stranger": {"comments": [skip_comment(user="stranger")]},
        "line-for-old-head": {"comments": [skip_comment(sha=OLD)]},
        "line-edited": {"comments": [skip_comment(edited=True)]},
        "no-line": {"comments": []},
        "events-unreadable": {"broken": (f"/issues/{NUMBER}/events",)},
        "reviews-unreadable": {"broken": (f"/pulls/{NUMBER}/reviews",)},
    }.items(),
    ids=lambda kv: kv[0],
)
def test_an_invalid_skip_never_passes_the_switch_on_a_strict_pr(
    monkeypatch, capsys, tmp_path, broken
) -> None:
    # Either the skip fails the check itself, or it has no effect and the model reviews
    # (its high finding fails); never a pass.
    api = skip_api(**broken[1])
    status, _ = drive(monkeypatch, capsys, tmp_path, api, off="true")
    assert status == 1
    assert api.model <= 1


def test_skip_without_its_label_does_nothing(monkeypatch, capsys, tmp_path) -> None:
    api = skip_api(labels=["security"])
    status, _ = drive(monkeypatch, capsys, tmp_path, api, off="true")
    assert (status, api.model) == (1, 1)


# --- 3. a review by another account: only a full run is kept, the model never runs -------


def review(monkeypatch, capsys, tmp_path, api: Fake) -> tuple[int, str]:
    return drive(monkeypatch, capsys, tmp_path, api, event="pull_request_review")


def full_green(**kw: Any) -> Fake:
    """The newest run on the head is a full green review by the model; the model would
    now find a high finding, so a kept verdict passes and a new review fails."""
    base: dict[str, Any] = {"checks": [check_run(1)], "notes": {1: state()}}
    return Fake(**{**base, **kw})


def test_a_full_green_run_is_kept_on_an_ordinary_pr(monkeypatch, capsys, tmp_path) -> None:
    api = full_green()
    status, _ = review(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model) == (0, 0)


def test_a_full_red_run_is_kept_red(monkeypatch, capsys, tmp_path) -> None:
    api = full_green(checks=[check_run(1, "failure")], notes={1: state(high=1)}, findings=[])
    status, _ = review(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model) == (1, 0)


@pytest.mark.parametrize("case", [c for c in STRICT_CASES if c not in UNKEPT])
def test_a_strict_pr_outside_github_keeps_a_full_run(monkeypatch, capsys, tmp_path, case) -> None:
    api = full_green(**STRICT_CASES[case])
    status, _ = review(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model) == (0, 0)


@pytest.mark.parametrize("case", UNKEPT)
def test_on_a_pr_that_changes_github_nothing_is_kept(monkeypatch, capsys, tmp_path, case) -> None:
    api = full_green(**STRICT_CASES[case])
    status, _ = review(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model) == (1, 0)


NOT_FULL = {
    # green without counts: a pass in an outage, the switch, a skip or a kept verdict
    "green-without-counts": {"notes": {}},
    "counts-of-another-title": {
        "notes": {1: [{"title": "other", "message": "high=0 medium=0 low=0"}]}
    },
    "green-with-a-high-finding": {"notes": {1: state(high=1)}},  # risk-ack
    "red-without-a-high-finding": {"checks": [check_run(1, "failure")]},
    "other-workflow-file": {"runs": {1: this_workflow(path=".github/workflows/x.yml")}},
    "other-pr": {"runs": {1: this_workflow(number=NUMBER + 1)}},
    "other-base": {"runs": {1: this_workflow(base="release")}},
    "not-a-job-of-the-run": {"jobs": {1: [{"id": 77, "name": "ai-review"}]}},
    "job-of-another-name": {"jobs": {1: [{"id": 1, "name": "lint"}]}},
    "annotations-unreadable": {"broken": ("/annotations",)},
    "run-unreadable": {"broken": ("/actions/runs/1",)},
}


@pytest.mark.parametrize("case", list(NOT_FULL))
def test_a_run_that_was_no_full_review_is_never_kept(monkeypatch, capsys, tmp_path, case) -> None:
    api = full_green(**NOT_FULL[case])
    status, out = review(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model) == (1, 0), out


def test_an_older_full_run_does_not_cover_a_newer_outage_pass(
    monkeypatch, capsys, tmp_path
) -> None:
    # Run 1 was a full green review, run 2 (newer) passed in an outage without counts:
    # the newest run decides and it was no full review.
    api = full_green(
        checks=[check_run(1, at="2026-12-20T09:00:00Z"), check_run(2, at="2026-12-20T10:00:00Z")],
        notes={1: state()},
    )
    status, _ = review(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model) == (1, 0)


def test_repeated_reviews_by_strangers_never_call_the_model(monkeypatch, capsys, tmp_path) -> None:
    # N330-1 of the first round: nobody outside can spend the budget of the review.
    for labels, notes in ((["security"], {1: state()}), ([], {}), ([], {1: state(high=1)})):
        api = full_green(labels=labels, notes=notes)
        for _ in range(3):
            review(monkeypatch, capsys, tmp_path, api)
        assert api.model == 0


@pytest.mark.parametrize(
    "checks",
    {
        "none": [],
        "queued": [check_run(1, None, status="queued")],
        "running": [check_run(1, None, status="in_progress")],
        "cancelled": [check_run(1, "cancelled")],
        "skipped": [check_run(1, "skipped")],
    }.items(),
    ids=lambda kv: kv[0],
)
def test_without_a_finished_run_the_check_fails_without_the_model(
    monkeypatch, capsys, tmp_path, checks
) -> None:
    api = Fake(checks=checks[1], notes={1: state()})
    status, _ = review(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model) == (1, 0)


def test_the_jobs_own_run_is_not_kept(monkeypatch, capsys, tmp_path) -> None:
    # The only green full run is this job itself: nothing else finished.
    own = check_run(3, actions_run=OWN_RUN)
    api = Fake(checks=[own], notes={3: state()}, jobs={OWN_RUN: [{"id": 3, "name": "ai-review"}]})
    status, _ = review(monkeypatch, capsys, tmp_path, api)
    assert (status, api.model) == (1, 0)
