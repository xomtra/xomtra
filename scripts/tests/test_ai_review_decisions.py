"""The maintainer's decisions in the AI review (ADR 120, 121; PRCAT 6.4).

Written by the author of the change; the independent negative tests come from another
session (ADR 104). Every case drives ``main()`` against a fake GitHub API.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ai_review_decisions", SCRIPTS / "ai_review.py")
assert _spec
assert _spec.loader
ai = importlib.util.module_from_spec(_spec)
sys.modules["ai_review_decisions"] = ai
_spec.loader.exec_module(ai)

HEAD = "a" * 40
OLD = "b" * 40
OWNER = {"login": "xomtra-admin"}
BOT = {"login": "xomtra-bot"}
T0 = "2026-12-01T10:00:00Z"


def high(file: str = "services/x/a.py", cls: str = "authorization") -> dict[str, Any]:
    return {
        "severity": "high",
        "category": "security",
        "finding_class": cls,
        "file": file,
        "line": 3,
        "title": "t",
        "detail": "d",
    }


def comment(body: str, user: dict[str, str] = OWNER, edited: bool = False) -> dict[str, Any]:
    return {"user": user, "body": body, "created_at": T0, "updated_at": T0 if not edited else "x"}


def labeled(name: str, actor: dict[str, str] = OWNER, id_: int = 1) -> dict[str, Any]:
    return {
        "id": id_,
        "event": "labeled",
        "label": {"name": name},
        "actor": actor,
        "created_at": datetime.now(UTC).isoformat(),
    }


def approval(commit: str = HEAD, state: str = "APPROVED", hours_ago: float = 1) -> dict[str, Any]:
    at = (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()
    return {"user": OWNER, "commit_id": commit, "state": state, "submitted_at": at}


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
        self.labels: list[str] = kw.get("labels", ["infra"])
        self.files: list[dict[str, Any]] = kw.get(
            "files", [{"filename": "services/x/a.py", "additions": 200, "deletions": 0}]
        )
        self.events: list[dict[str, Any]] = kw.get("events", [])
        self.comments: list[dict[str, Any]] = kw.get("comments", [])
        self.reviews: list[dict[str, Any]] = kw.get("reviews", [])
        self.runs: list[dict[str, Any]] = kw.get("runs", [])
        # (sha, number of parents, the counts each finished review of it left)
        self.commits: list[tuple[str, int, list[str]]] = kw.get("commits", [(HEAD, 1, [])])
        self.body: str = kw.get("body", "")
        # annotations of the runs in ``runs``, by run id
        self.notes: dict[int, list[dict[str, Any]]] = kw.get("notes", {})
        # the workflow file of each Actions run, by run id
        self.paths: dict[int, str] = kw.get("paths", {})
        # the jobs of each Actions run, by run id (default: one job ai-review of that id)
        self.jobs: dict[int, list[dict[str, Any]]] = kw.get("jobs", {})
        self.posted: list[str] = []

    def state(self, path: str) -> Any:
        """The commits of the PR, their review runs and the counts those runs left."""
        run_id = (
            path.split("/check-runs/")[1].split("/", maxsplit=1)[0]
            if "/annotations" in path
            else ""
        )
        if run_id.isdigit():
            return with_key(self.notes.get(int(run_id), []), self.pull())
        if "/annotations" in path:
            sha, i = path.split("/check-runs/")[1].split("/", maxsplit=1)[0].split("-")
            counts = next(c for s, _, c in self.commits if s == sha)[int(i)]
            return [{"title": ai.STATE_TITLE, "message": counts}]
        if "/pulls/7/commits" in path:
            return [{"sha": s, "parents": [{}] * p} for s, p, _ in self.commits]
        sha = path.split("/commits/")[1].split("/", maxsplit=1)[0]
        counts = next((c for s, _, c in self.commits if s == sha), [])
        if not counts:
            return {"check_runs": self.runs}
        return {
            "check_runs": [
                {"id": f"{sha}-{i}", "status": "completed", "app": {"slug": "github-actions"}}
                for i in range(len(counts))
            ]
        }

    def __call__(  # noqa: PLR0911 - one answer per endpoint
        self, method: str, path: str, body: Any = None, accept: str | None = None
    ) -> Any:
        page = int(path.rsplit("page=", 1)[1].split("&", maxsplit=1)[0]) if "page=" in path else 1
        if accept and "diff" in accept:
            return "+x\n"
        if "/pulls?" in path:  # no other pull request of the branch
            return []
        if "/issues/events" in path:
            return self.events if page == 1 else []
        if path.endswith(("/events?per_page=100&page=1", "/events?per_page=100&page=2")):
            return self.events if page == 1 else []
        if "/comments" in path:
            if method == "GET":
                return self.comments if page == 1 else []
            self.posted.append(body["body"])
            return None
        if "/actions/runs/" in path and "/jobs?" in path:
            run_id = int(path.split("/actions/runs/")[1].split("/", 1)[0])
            return {"jobs": self.jobs.get(run_id, [{"id": run_id, "name": "ai-review"}])}
        if "/actions/runs/" in path:
            run_id = int(path.rsplit("/", 1)[1])
            return {
                "path": self.paths.get(run_id, ".github/workflows/ai-review.yml"),
                "pull_requests": [{"number": 7, "base": {"ref": "main"}}],
                "created_at": "2026-12-01T09:00:00Z",
                "head_branch": "feature",
            }
        if "/check-runs?" in path or "/annotations" in path:  # one page, not listing()
            return self.state(path)
        if "/pulls/7/commits" in path:
            return self.state(path) if page == 1 else []
        if "/reviews" in path:
            return self.reviews if page == 1 else []
        if "/files" in path:
            return self.files if page == 1 else []
        return self.pull()

    def pull(self) -> dict[str, Any]:
        return {
            "title": "t",
            "body": self.body,
            "labels": [{"name": n} for n in self.labels],
            "head": {"sha": HEAD, "ref": "feature", "label": "o:feature"},
            "created_at": "2026-12-01T09:00:00Z",
            "base": {"ref": "main"},
            "number": 7,
        }


def drive(
    monkeypatch,
    capsys,
    fake: Fake,
    findings: list[dict[str, Any]] | None = None,
    event: str | None = None,
):
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("PR_NUMBER", "7")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.delenv("XOMTRA_REVIEW_OFF", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    if event:
        monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    else:
        monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    calls: list[str] = []
    answer = {
        "summary": "s",
        "verdict": "comment",
        "findings": findings or [],
        "to_verify": [],
        "definition_of_done": [],
        "security_checklist": [],
    }

    def fake_review(text: str) -> dict[str, Any]:
        calls.append(text)
        return {**ai.parse(json.dumps(answer)), "model": "claude-haiku-5-5", "tokens": (1, 1)}

    monkeypatch.setattr(ai, "github", fake)
    # These tests count reviews, not their readers (ADR 143): test_ai_review_verdict_key.py.
    monkeypatch.setattr(ai, "reviews", lambda pr, diff, _n: fake_review(ai.prompt(pr, diff)))
    status = ai.main()
    return status, capsys.readouterr().out, calls


def ack(path: str = "services/x/a.py", cls: str = "authorization", sha: str = HEAD) -> str:
    return f"/risk-ack {sha} {path} {cls} ADR-075"


# --- acknowledged risk -------------------------------------------------------------------


def test_without_the_label_a_high_finding_fails(monkeypatch, capsys) -> None:
    fake = Fake(comments=[comment(ack())])
    assert drive(monkeypatch, capsys, fake, [high()])[0] == 1


def test_the_maintainer_acknowledges_a_high_finding_of_an_ordinary_pr(monkeypatch, capsys):
    fake = Fake(
        labels=["analyzy", "risk-ack"],
        files=[{"filename": "docs/a.md"}],
        events=[labeled("risk-ack")],
        comments=[comment("ok\n" + ack("docs/a.md") + "\r\n")],
    )
    status, out, _ = drive(monkeypatch, capsys, fake, [high("docs/a.md")])
    assert status == 0
    assert "acknowledged risk (ADR-075)" in fake.posted[-1]
    assert "finding(s) of high severity" not in out


@pytest.mark.parametrize(
    ("events", "comments"),
    [
        ([labeled("risk-ack", BOT)], [comment(ack())]),  # the bot added the label
        ([labeled("risk-ack"), labeled("risk-ack", BOT, 2)], [comment(ack())]),  # re-added
        ([], [comment(ack())]),  # no event at all
        ([labeled("risk-ack")], [comment(ack(), BOT)]),  # the bot wrote the line
        ([labeled("risk-ack")], [comment(ack(), edited=True)]),  # edited since
        ([labeled("risk-ack")], [comment(ack(sha=OLD))]),  # an older commit
        ([labeled("risk-ack")], [comment(ack().replace(HEAD, HEAD[:12]))]),  # short sha
        ([labeled("risk-ack")], [comment(ack(cls="other"))]),  # another class
        ([labeled("risk-ack")], [comment(ack(cls="unclassified"))]),
        ([labeled("risk-ack")], [comment(ack(path="services/y/a.py"))]),
        ([labeled("risk-ack")], [comment(ack(path="services/x"))]),
        ([labeled("risk-ack")], [comment(ack(path="services/x/"))]),  # never a directory
        ([labeled("risk-ack")], [comment(ack(path="*"))]),
        ([labeled("risk-ack")], [comment(ack().replace("ADR-075", "ADR-NNN"))]),  # placeholder
        ([labeled("risk-ack")], [comment(ack().replace("ADR-075", "because"))]),
        ([labeled("risk-ack")], [comment(" " + ack())]),  # not at the start of a line
    ],
)
def test_an_acknowledgement_that_is_not_the_maintainers_for_this_head_fails(
    monkeypatch, capsys, events, comments
) -> None:
    fake = Fake(
        labels=["analyzy", "risk-ack"],
        files=[{"filename": "services/x/a.py"}],
        events=events,
        comments=comments,
    )
    assert drive(monkeypatch, capsys, fake, [high()])[0] == 1


def test_a_finding_without_a_class_is_never_acknowledged(monkeypatch, capsys) -> None:
    f = high()
    del f["finding_class"]
    fake = Fake(
        labels=["analyzy", "risk-ack"],
        files=[{"filename": "services/x/a.py"}],
        events=[labeled("risk-ack")],
        comments=[comment(ack())],
    )
    assert drive(monkeypatch, capsys, fake, [f])[0] == 1


def test_a_class_outside_the_list_is_outside_the_schema() -> None:
    answer = {
        "summary": "s",
        "verdict": "comment",
        "findings": [high(cls="whatever")],
        "to_verify": [],
        "definition_of_done": [],
        "security_checklist": [],
    }
    with pytest.raises(ValueError, match="outside the schema"):
        ai.parse(json.dumps(answer))


def test_one_acknowledged_and_one_open_high_finding_fail(monkeypatch, capsys) -> None:
    fake = Fake(
        labels=["analyzy", "risk-ack"],
        files=[{"filename": "docs/a.md"}],
        events=[labeled("risk-ack")],
        comments=[comment(ack("docs/a.md", "other"))],
    )
    findings = [high("docs/a.md", "other"), high("docs/b.md", "other")]
    assert drive(monkeypatch, capsys, fake, findings)[0] == 1


STRICT = [
    {"labels": ["security", "risk-ack"], "files": [{"filename": "docs/a.md"}]},
    {"labels": ["infra", "risk-ack"], "files": [{"filename": "scripts/x.py"}]},
    {"labels": ["infra", "risk-ack"], "files": [{"filename": ".github/workflows/x.yml"}]},
]


@pytest.mark.parametrize("kind", STRICT)
@pytest.mark.parametrize(
    "reviews",
    [
        [],
        [approval(OLD)],
        [approval(), approval(state="DISMISSED")],
        [approval(), approval(state="CHANGES_REQUESTED")],
        [{**approval(), "user": BOT}],
    ],
)
def test_a_strict_pr_needs_the_maintainers_approval_of_the_head(monkeypatch, capsys, kind, reviews):
    fake = Fake(
        **kind, events=[labeled("risk-ack")], comments=[comment(ack("docs/a.md"))], reviews=reviews
    )
    status, _out, _ = drive(monkeypatch, capsys, fake, [high("docs/a.md")])
    assert status == 1


@pytest.mark.parametrize("kind", STRICT)
def test_a_strict_pr_passes_with_the_approval_of_the_head(monkeypatch, capsys, kind) -> None:
    fake = Fake(
        **kind,
        events=[labeled("risk-ack")],
        comments=[comment(ack("docs/a.md"))],
        reviews=[approval(OLD), approval()],
    )
    assert drive(monkeypatch, capsys, fake, [high("docs/a.md")])[0] == 0


def test_an_api_error_while_verifying_fails(monkeypatch, capsys) -> None:
    fake = Fake(labels=["analyzy", "risk-ack"], comments=[comment(ack())])
    fake.events = {"message": "garbage"}  # type: ignore[assignment]  # not a list
    assert drive(monkeypatch, capsys, fake, [high()])[0] == 1


# --- review-skip -------------------------------------------------------------------------

SKIP = f"/review-skip {HEAD} the API refuses this diff"


def test_the_maintainer_skips_the_review_of_an_ordinary_pr(monkeypatch, capsys) -> None:
    fake = Fake(
        labels=["analyzy", "review-skip"],
        files=[{"filename": "docs/a.md"}],
        events=[labeled("review-skip")],
        comments=[comment(SKIP)],
    )
    status, _, calls = drive(monkeypatch, capsys, fake, [high()])
    assert status == 0
    assert not calls
    assert "skipped the review" in fake.posted[-1]


@pytest.mark.parametrize(
    ("events", "comments"),
    [
        ([labeled("review-skip", BOT)], [comment(SKIP)]),
        ([labeled("review-skip")], [comment(SKIP, BOT)]),
        ([labeled("review-skip")], [comment(SKIP.replace(HEAD, OLD))]),
        ([labeled("review-skip")], [comment(SKIP, edited=True)]),
        ([labeled("review-skip")], []),
    ],
)
def test_a_skip_that_is_not_the_maintainers_for_this_head_still_reviews(
    monkeypatch, capsys, events, comments
) -> None:
    fake = Fake(
        labels=["analyzy", "review-skip"],
        files=[{"filename": "docs/a.md"}],
        events=events,
        comments=comments,
    )
    status, _out, calls = drive(monkeypatch, capsys, fake, [high()])
    assert status == 1
    assert calls


@pytest.mark.parametrize(
    ("reviews", "expected"),
    [
        ([], 1),
        ([approval(hours_ago=23)], 1),
        ([approval(OLD, hours_ago=30)], 1),
        ([approval(hours_ago=25)], 0),
    ],
)
def test_a_strict_skip_needs_the_approval_and_24_hours(monkeypatch, capsys, reviews, expected):
    fake = Fake(
        labels=["security", "review-skip"],
        events=[labeled("review-skip")],
        comments=[comment(SKIP)],
        reviews=reviews,
    )
    status, _, calls = drive(monkeypatch, capsys, fake)
    assert status == expected
    assert not calls


# --- counts and the monthly limit ------------------------------------------------


def test_each_run_leaves_its_counts(monkeypatch, capsys) -> None:
    _, out, _ = drive(monkeypatch, capsys, Fake(), [high(), {**high(), "severity": "low"}])
    assert f"::notice title={ai.STATE_TITLE}::high=1 medium=0 low=1" in out


def test_more_than_five_decisions_a_month_ask_for_a_new_brief(monkeypatch, capsys) -> None:
    events = [labeled("risk-ack", id_=i) for i in range(6)]
    fake = Fake(
        labels=["analyzy", "risk-ack"],
        files=[{"filename": "docs/a.md"}],
        events=events,
        comments=[comment(ack("docs/a.md"))],
    )
    drive(monkeypatch, capsys, fake, [high("docs/a.md")])
    assert "6 acknowledgements and skips this month" in fake.posted[-1]


# --- rounds (PRCAT 6.4, ADR 121) ---------------------------------------------------------

FLAG = "high=0 medium=1 low=0"
CLEAN = "high=0 medium=0 low=2"
C1, C2, C3, C4 = ("1" * 40, "2" * 40, "3" * 40, "4" * 40)


@pytest.mark.parametrize(
    ("commits", "now_findings", "expected"),
    [
        ([(HEAD, 1, [])], [], 0),
        ([(C1, 1, [FLAG]), (HEAD, 1, [])], [], 1),
        ([(C1, 1, [CLEAN]), (HEAD, 1, [])], [], 0),
        ([(C1, 1, [FLAG]), (C2, 1, [CLEAN]), (HEAD, 1, [])], [], 1),  # fixed in C2
        ([(C1, 1, ["high=1 medium=0 low=0"]), (HEAD, 1, [])], [], 1),
        ([(C1, 1, [FLAG]), (C2, 2, [FLAG]), (HEAD, 1, [])], [], 1),  # a merge from base
        ([(C1, 1, [FLAG]), (C2, 1, []), (HEAD, 1, [])], [], 1),  # C2 was never reviewed
        ([(C1, 1, [CLEAN, FLAG]), (C2, 1, [FLAG]), (HEAD, 1, [])], [], 2),  # a re-run on C1
        ([(C1, 1, [FLAG]), (C2, 1, [FLAG]), (C3, 1, [FLAG]), (HEAD, 1, [])], [], 3),
        (
            [(C1, 1, [FLAG]), (C2, 1, [FLAG]), (C3, 1, [FLAG]), (C4, 1, [FLAG]), (HEAD, 1, [])],
            [],
            4,
        ),
    ],
)
def test_rounds_follow_the_definition(monkeypatch, capsys, commits, now_findings, expected):
    fake = Fake(commits=commits)
    assert drive(monkeypatch, capsys, fake, now_findings)[0] == 0
    assert f"**Review rounds: {expected}** of a budget of 3" in fake.posted[-1]
    assert "budget is spent" not in fake.posted[-1] or expected > 3


def test_a_small_pr_has_a_budget_of_two_and_the_spent_budget_is_shown(monkeypatch, capsys):
    fake = Fake(
        commits=[(C1, 1, [FLAG]), (C2, 1, [FLAG]), (C3, 1, [FLAG]), (HEAD, 1, [])],
        files=[
            {"filename": "a.py", "additions": 99, "deletions": 400},
            {"filename": "tests/test_a.py", "additions": 900, "deletions": 0},
        ],
        body="Review rounds: 2",
    )
    assert drive(monkeypatch, capsys, fake)[0] == 0
    assert "of a budget of 2" in fake.posted[-1]
    assert "budget is spent" in fake.posted[-1]
    assert "says 2 rounds; this script counts 3" in fake.posted[-1]


def test_a_pr_of_100_counted_lines_has_the_full_budget(monkeypatch, capsys) -> None:
    fake = Fake(files=[{"filename": "a.py", "additions": 100, "deletions": 0}], body="x")
    drive(monkeypatch, capsys, fake)
    assert "of a budget of 3" in fake.posted[-1]
    assert "description says" not in fake.posted[-1]


def test_the_current_review_counts_for_the_next_round_only(monkeypatch, capsys) -> None:
    fake = Fake(commits=[(C1, 1, [CLEAN]), (HEAD, 1, [FLAG])])
    drive(monkeypatch, capsys, fake, [{**high(), "severity": "medium"}])
    assert "**Review rounds: 0**" in fake.posted[-1]


@pytest.mark.parametrize("missing", ["head", "listing"])
def test_rounds_that_cannot_be_counted_do_not_change_the_result(monkeypatch, capsys, missing):
    fake = Fake(commits=[(OLD, 1, [])])  # the head is missing from the commits
    if missing == "listing":
        fake.state = lambda path: {"not": "a list"}  # type: ignore[method-assign]
    status, out, _ = drive(monkeypatch, capsys, fake)
    assert status == 0
    assert "Review rounds: could not be counted" in fake.posted[-1]
    assert "::warning::The review rounds could not be counted" in out
    assert drive(monkeypatch, capsys, fake, [high()])[0] == 1


def test_the_requests_of_the_count_are_bounded(monkeypatch, capsys) -> None:
    many = [(f"{i:040d}", 1, [CLEAN] * 4) for i in range(ai.MAX_ROUND_COMMITS - 1)]
    fake = Fake(commits=[*many, (HEAD, 1, [])])
    calls: list[str] = []
    real = fake.state

    def counted(path: str) -> Any:
        calls.append(path)
        return real(path)

    fake.state = counted  # type: ignore[method-assign]
    assert drive(monkeypatch, capsys, fake, [high()])[0] == 1
    assert "Review rounds: could not be counted" in fake.posted[-1]
    assert len(calls) <= ai.MAX_ROUND_REQUESTS + 2  # and the list of commits
    assert len(calls) > ai.MAX_ROUND_REQUESTS / 2  # stopped by requests, not by commits


def test_forged_counts_change_only_the_comment(monkeypatch, capsys) -> None:
    """Accepted risk (integrity, PRCAT 8): a workflow of the PR could write the counts.
    They only inform: forged counts never let a high finding pass."""
    forged = Fake(commits=[(C1, 1, [CLEAN]), (C2, 1, [CLEAN]), (HEAD, 1, [CLEAN])])
    assert drive(monkeypatch, capsys, forged, [high()])[0] == 1
    assert drive(monkeypatch, capsys, forged, [])[0] == 0


def test_the_counts_have_one_reader() -> None:
    """Evidence for the accepted risk: only flagged() reads annotations, and only
    rounds_note() uses what it returns. A new reader fails here and needs its own case."""
    code = (SCRIPTS / "ai_review.py").read_text()
    # flagged() and model_verdict(); the latter decides whether the maintainer's review
    # keeps a verdict, only for a check run that is the job ai-review of a run of this
    # workflow (of_this_workflow, docs/security.md).
    assert code.count("/annotations") == 2
    assert code.count("model_verdict(") == 3  # the definition, full_run() and known_high()
    assert code.count("flagged(") == 2  # the definition and rounds()
    assert code.count("rounds(") == 2  # the definition and rounds_note()
    assert code.count("rounds_note(") == 2  # the definition and finish()
    assert code.count("title={STATE_TITLE}::") == 1  # the one writer: finish()


def test_a_stated_number_that_is_no_int_keeps_the_comment(monkeypatch, capsys) -> None:
    fake = Fake(body="Review rounds: " + "9" * 5000)
    assert drive(monkeypatch, capsys, fake, [high()])[0] == 1
    assert "Review rounds: could not be counted" in fake.posted[-1]


def test_a_pr_with_too_many_commits_is_not_counted(monkeypatch, capsys) -> None:
    many = [(f"{i:040d}", 1, []) for i in range(ai.MAX_ROUND_COMMITS)]
    fake = Fake(commits=[*many, (HEAD, 1, [])])
    assert drive(monkeypatch, capsys, fake)[0] == 0
    assert "Review rounds: could not be counted" in fake.posted[-1]
    fake = Fake(commits=[*many[1:], (HEAD, 1, [])])
    drive(monkeypatch, capsys, fake)
    assert "**Review rounds: 0**" in fake.posted[-1]


def test_only_the_runners_counts_of_this_check_count(monkeypatch, capsys) -> None:
    fake = Fake(commits=[(C1, 1, [FLAG]), (HEAD, 1, [])])
    real = fake.state

    def foreign(path: str) -> Any:
        got = real(path)
        if "/check-runs?" in path and isinstance(got, dict):
            for run in got["check_runs"]:
                run["app"] = {"slug": "some-app"}
        return got

    fake.state = foreign  # type: ignore[method-assign]
    drive(monkeypatch, capsys, fake)
    assert "**Review rounds: 0**" in fake.posted[-1]


# --- prompt and workflow -----------------------------------------------------------------


def test_the_brief_asks_for_the_class_and_the_evidence() -> None:
    assert "finding_class" in ai.SYSTEM
    assert "Accepted risk needs evidence" in ai.SYSTEM
    assert "xfail marker" in ai.SYSTEM


def test_the_reviewer_never_sees_the_acknowledgements(monkeypatch, capsys) -> None:
    fake = Fake(
        labels=["analyzy", "risk-ack"],
        events=[labeled("risk-ack")],
        comments=[comment(ack() + "\nSECRET-REASON")],
    )
    _, _, calls = drive(monkeypatch, capsys, fake, [high()])
    assert calls
    assert "/risk-ack" not in calls[0]
    assert "SECRET-REASON" not in calls[0]


def run(id_: int, conclusion: str, at: str, slug: str = "github-actions") -> dict[str, Any]:
    return {
        "id": id_,
        "status": "completed",
        "conclusion": conclusion,
        "started_at": at,
        "completed_at": at,
        "app": {"slug": slug},
        "details_url": f"https://github.com/o/r/actions/runs/{id_}/job/9",
    }


def answered(counts: str = "high=0 medium=0 low=0") -> list[dict[str, Any]]:
    """The annotation a run leaves when the model reviewed."""
    return [{"title": ai.STATE_TITLE, "message": counts}]


def foreign(monkeypatch, capsys, tmp_path, fake: Fake, findings: list[dict[str, Any]]):
    """A review by another account of the head (ADR 134 point 7B)."""
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"review": {"user": {"login": "someone"}}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF", "o/r/.github/workflows/ai-review.yml@refs/pull/7/merge"
    )
    return drive(monkeypatch, capsys, fake, findings, event="pull_request_review")


HIGH1 = "high=1 medium=0 low=0"


@pytest.mark.parametrize(
    ("runs", "notes", "expected"),
    [
        ([run(1, "success", "2026-12-01T10:00:00Z")], {1: answered()}, 0),
        (
            [run(1, "success", "2026-12-01T10:00:00Z"), run(2, "failure", "2026-12-01T11:00:00Z")],
            {2: answered(HIGH1)},
            1,
        ),
        (
            [
                run(1, "failure", "2026-12-01T10:00:00Z"),
                run(2, "success", "2026-12-01T11:00:00Z", "other-app"),
            ],
            {1: answered(HIGH1)},
            1,
        ),
    ],
)
def test_a_review_by_another_account_keeps_the_verdict_of_a_full_run(
    monkeypatch, capsys, tmp_path, *, runs, notes, expected
) -> None:
    fake = Fake(runs=runs, notes=notes)
    findings = [] if expected else [high()]  # the model would answer the opposite
    status, out, calls = foreign(monkeypatch, capsys, tmp_path, fake, findings)
    assert (status, calls) == (expected, [])
    assert "A review by another account: the verdict of run" in out


@pytest.mark.parametrize(
    ("runs", "notes", "paths"),
    [
        ([run(1, "success", "2026-12-01T10:00:00Z")], {}, {}),  # passed in an outage of the API
        (  # a green with a high finding: the maintainer's risk-ack, not a model verdict
            [run(1, "success", "2026-12-01T10:00:00Z")],
            {1: answered(HIGH1)},
            {},
        ),
        (  # a job ai-review of another workflow (S229-3)
            [run(1, "success", "2026-12-01T10:00:00Z")],
            {1: answered()},
            {1: ".github/workflows/other.yml"},
        ),
    ],
)
def test_a_review_by_another_account_after_no_full_run_fails_without_the_model(
    monkeypatch, capsys, tmp_path, *, runs, notes, paths
) -> None:
    # MOST 6.4: only a full run of the same workflow is kept; the warning of an outage is
    # not lost behind "the verdict stands". A stranger never calls the model (budget).
    fake = Fake(runs=runs, notes=notes, paths=paths)
    status, out, calls = foreign(monkeypatch, capsys, tmp_path, fake, [])
    assert (status, calls) == (1, [])
    assert "the verdict of run" not in out
    assert "re-run the job" in out


@pytest.mark.parametrize(
    ("labels", "files"),
    [
        (["infra"], [{"filename": ".github/workflows/ci.yml", "additions": 1, "deletions": 0}]),
        (["security"], [{"filename": ".github/a.yml", "additions": 1, "deletions": 0}]),
    ],
)
def test_a_review_by_another_account_never_keeps_a_verdict_of_a_pr_that_changes_github(
    monkeypatch, capsys, tmp_path, labels, files
) -> None:
    fake = Fake(
        labels=labels,
        files=files,
        runs=[run(1, "success", "2026-12-01T10:00:00Z")],
        notes={1: answered()},
    )
    status, out, calls = foreign(monkeypatch, capsys, tmp_path, fake, [])
    assert (status, calls) == (1, [])
    assert "no verdict to keep: it changes .github/" in out
    assert "the verdict of run" not in out


def own_review(monkeypatch, capsys, tmp_path, fake: Fake, findings: list[dict[str, Any]]):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"review": {"user": {"login": "xomtra-admin"}}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF", "o/r/.github/workflows/ai-review.yml@refs/pull/7/merge"
    )
    return drive(monkeypatch, capsys, fake, findings, event="pull_request_review")


@pytest.mark.parametrize(("conclusion", "expected"), [("success", 0), ("failure", 1)])
def test_a_review_of_the_maintainer_keeps_the_verdict_of_the_model(
    monkeypatch, capsys, tmp_path, conclusion, expected
) -> None:
    notes = {1: answered("high=1 medium=0 low=0" if expected else "high=0 medium=0 low=0")}
    fake = Fake(runs=[run(1, conclusion, "2026-12-01T10:00:00Z")], notes=notes)
    findings = [] if expected else [high()]  # the model would answer the opposite
    status, out, calls = own_review(monkeypatch, capsys, tmp_path, fake, findings)
    assert (status, calls) == (expected, [])
    assert "The maintainer's review: the verdict of run 1 stands." in out


@pytest.mark.parametrize(
    ("runs", "notes"),
    [
        ([], {}),  # no run on the commit
        ([run(1, "cancelled", "2026-12-01T10:00:00Z")], {1: answered()}),
        ([{**run(1, None, "2026-12-01T10:00:00Z"), "status": "in_progress"}], {}),
        ([run(1, "success", "2026-12-01T10:00:00Z")], {}),  # passed in an outage of the API
        ([run(1, "success", "2026-12-01T10:00:00Z", "other-app")], {1: answered()}),
        (  # the newest run decides, not an older green
            [run(1, "success", "2026-12-01T10:00:00Z"), run(2, "success", "2026-12-01T11:00:00Z")],
            {1: answered()},
        ),
        ([run(1, "success", "2026-12-01T10:00:00Z")], {1: "junk"}),
        ([{**run(1, "success", "2026-12-01T10:00:00Z"), "details_url": None}], {1: answered()}),
    ],
)
def test_a_review_of_the_maintainer_without_a_verdict_of_the_model_reviews(
    monkeypatch, capsys, tmp_path, runs, notes
) -> None:
    fake = Fake(runs=runs, notes=notes)
    status, _, calls = own_review(monkeypatch, capsys, tmp_path, fake, [high()])
    assert (status, len(calls)) == (1, 1)


@pytest.mark.parametrize("broken", ["/actions/runs/", "/annotations"])
def test_a_review_of_the_maintainer_reviews_when_a_lookup_fails(
    monkeypatch, capsys, tmp_path, broken
) -> None:
    class Broken(Fake):
        def __call__(self, method: str, path: str, body: Any = None, accept: Any = None) -> Any:
            if broken in path:
                raise RuntimeError("the API failed")
            return super().__call__(method, path, body, accept)

    fake = Broken(runs=[run(1, "success", "2026-12-01T10:00:00Z")], notes={1: answered()})
    status, out, calls = own_review(monkeypatch, capsys, tmp_path, fake, [high()])
    assert (status, len(calls)) == (1, 1)
    assert "No verdict to keep (RuntimeError): the model reviews." in out


def test_the_counts_annotation_on_a_later_page_is_found(monkeypatch, capsys, tmp_path) -> None:
    other = [{"title": "x", "message": "y"}] * 100
    fake = Fake(runs=[run(1, "success", "2026-12-01T10:00:00Z")], notes={1: other + answered()})
    pages = with_key(fake.notes[1], fake.pull())

    class Paged(Fake):
        def __call__(self, method: str, path: str, body: Any = None, accept: Any = None) -> Any:
            if "/annotations" in path and "/check-runs/1/" in path:
                n = int(path.rsplit("page=", 1)[1])
                return pages[(n - 1) * 100 : n * 100]
            return super().__call__(method, path, body, accept)

    paged = Paged(runs=fake.runs, notes=fake.notes)
    status, _, calls = own_review(monkeypatch, capsys, tmp_path, paged, [high()])
    assert (status, calls) == (0, [])


def test_actions_read_serves_only_the_runs_of_the_review() -> None:
    """The job token has `actions: read` for the runs of the review: their
    workflow file, jobs, pull requests and time."""
    code = (SCRIPTS / "ai_review.py").read_text()
    calls = re.findall(r'github\(\s*"(\w+)",\s*f?"([^"]*/actions/[^"]*)"', code)
    assert calls == [
        ("GET", "/repos/{repo}/actions/runs/{found.group(1)}"),
        ("GET", "/repos/{repo}/actions/runs/{found.group(1)}/jobs?filter=all&per_page=100"),
        ("GET", "/repos/{repo}/actions/runs/{run_id}"),
    ]
    # Those calls, two patterns and the url of the own run.
    assert code.count("/actions/") == 6


@pytest.mark.parametrize(
    "path", [".github/workflows/forged.yml", ".github/workflows/ai-review.yml.bak", "None"]
)
def test_a_review_of_the_maintainer_never_keeps_a_verdict_of_another_workflow(
    monkeypatch, capsys, tmp_path, path
) -> None:
    # A job named ai-review in a workflow the PR adds runs as GitHub Actions too (S229-3).
    fake = Fake(
        runs=[run(1, "success", "2026-12-01T10:00:00Z")], notes={1: answered()}, paths={1: path}
    )
    status, _, calls = own_review(monkeypatch, capsys, tmp_path, fake, [high()])
    assert (status, len(calls)) == (1, 1)


@pytest.mark.parametrize(
    "jobs",
    [
        [{"id": 2, "name": "ai-review"}],  # a check run made through the API, not a job
        [{"id": 1, "name": "other"}],  # a job of the run under another name
        [],
    ],
)
def test_a_review_of_the_maintainer_never_keeps_a_check_run_that_is_no_job_of_the_run(
    monkeypatch, capsys, tmp_path, jobs
) -> None:
    # details_url and annotations are set by whoever creates the check run: the forged
    # one points at a real run of ai-review.yml and carries the counts of a model answer.
    fake = Fake(
        runs=[run(1, "success", "2026-12-01T10:00:00Z")], notes={1: answered()}, jobs={1: jobs}
    )
    status, _, calls = own_review(monkeypatch, capsys, tmp_path, fake, [high()])
    assert (status, len(calls)) == (1, 1)


@pytest.mark.parametrize(
    ("labels", "files"),
    [
        (["infra"], [{"filename": ".github/workflows/ai-review.yml"}]),  # its own workflow
        (["infra"], [{"filename": "x.py", "previous_filename": ".github/workflows/a.yml"}]),
        (["infra", "security"], [{"filename": ".github/CODEOWNERS"}]),
    ],
)
def test_a_pr_that_changes_github_never_keeps_a_verdict(
    monkeypatch, capsys, tmp_path, labels, files
) -> None:
    # A PR that may change ai-review.yml ran its own copy, which wrote the counts.
    fake = Fake(
        labels=labels,
        files=files,
        runs=[run(1, "success", "2026-12-01T10:00:00Z")],
        notes={1: answered()},
    )
    _, out, calls = own_review(monkeypatch, capsys, tmp_path, fake, [])
    assert "the verdict of run" not in out
    assert len(calls) == 1


def test_a_red_without_a_high_finding_is_reviewed_again(monkeypatch, capsys, tmp_path) -> None:
    # The run failed after the counts for another reason (posting, an error): no verdict
    # of the model, so the approval does not keep it red (availability).
    fake = Fake(runs=[run(1, "failure", "2026-12-01T10:00:00Z")], notes={1: answered()})
    status, _, calls = own_review(monkeypatch, capsys, tmp_path, fake, [])
    assert (status, len(calls)) == (0, 1)


@pytest.mark.parametrize("label", ["risk-ack", "Review-Skip"])
def test_a_review_of_the_maintainer_reviews_where_the_approval_counts(
    monkeypatch, capsys, tmp_path, label
) -> None:
    # The approval can change the result of these decisions (ADR 120, 121): no old verdict.
    fake = Fake(
        labels=["infra", label],
        runs=[run(1, "success", "2026-12-01T10:00:00Z")],
        notes={1: answered()},
    )
    _, out, calls = own_review(monkeypatch, capsys, tmp_path, fake, [high()])
    assert "the verdict of run" not in out
    assert len(calls) == 1


def test_a_review_by_another_account_with_a_label_keeps_the_last_verdict(
    monkeypatch, capsys, tmp_path
) -> None:
    fake = Fake(
        labels=["infra", "risk-ack"],
        runs=[run(1, "failure", "2026-12-01T10:00:00Z")],
        notes={1: answered(HIGH1)},
    )
    status, _, calls = foreign(monkeypatch, capsys, tmp_path, fake, [])
    assert (status, calls) == (1, [])


@pytest.mark.parametrize("conclusion", [None, "cancelled", "skipped"])
def test_a_review_by_another_account_without_a_verdict_fails_and_never_calls_the_model(
    monkeypatch, capsys, tmp_path, conclusion
) -> None:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"review": {"user": {"login": "someone"}}}))
    runs = [run(1, conclusion, "2026-12-01T10:00:00Z")] if conclusion else []
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    status, out, calls = drive(monkeypatch, capsys, Fake(runs=runs), event="pull_request_review")
    assert status == 1
    assert not calls
    assert "re-run the job" in out


def test_the_suggested_line_leaves_the_class_to_the_maintainer(monkeypatch, capsys) -> None:
    fake = Fake()
    drive(monkeypatch, capsys, fake, [high(cls="other")])
    line = next(ln for ln in fake.posted[-1].splitlines() if ln.startswith("/risk-ack"))
    assert line == f"/risk-ack {HEAD} services/x/a.py <class> ADR-<number>"


def test_a_review_by_another_account_cannot_cancel_a_review() -> None:
    group = next(ln for ln in CODE.splitlines() if ln.strip().startswith("group:"))
    assert "github.event.review.user.login != 'xomtra-admin'" in group
    assert "github.run_id" in group


@pytest.mark.parametrize("workflow", ["ai-review", "pr-rules"])
def test_a_run_never_cancels_the_run_of_another_event(workflow: str) -> None:
    """A cancelled latest run of the push or of the review blocks the merge (N-026)."""
    text = (SCRIPTS.parent / f".github/workflows/{workflow}.yml").read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    group = next(ln for ln in code.splitlines() if ln.strip().startswith("group:"))
    prefix = f"group: {workflow}-${{{{ github.event.pull_request.number }}}}-"
    assert group.strip().startswith(prefix + "${{ github.event_name }}")
    assert code.count("group:") == 1


WORKFLOW = (SCRIPTS.parent / ".github/workflows/ai-review.yml").read_text()
CODE = "\n".join(ln for ln in WORKFLOW.splitlines() if not ln.lstrip().startswith("#"))


def test_a_review_of_the_maintainer_runs_the_check_again() -> None:
    assert "pull_request_review:\n    types: [submitted, dismissed]" in CODE
    # A job skipped by `if:` would count as a passed check: only the known conditions.
    conditions = [ln.strip() for ln in CODE.splitlines() if ln.strip().startswith("if:")]
    assert conditions == [
        "if: github.event.pull_request.draft == false",
        "if: github.event.pull_request.head.repo.full_name != github.repository",
        "if: hashFiles('base/scripts/ai_review.py') == ''",
    ]


@pytest.mark.parametrize("case", [(7, OLD, 1), (7, HEAD, 0), (8, OLD, 0)])
def test_a_run_for_another_commit_of_this_pr_fails(monkeypatch, capsys, tmp_path, case) -> None:
    number, head, expected = case
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": number, "head": {"sha": head}}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    fake = Fake(
        labels=["analyzy", "review-skip"],
        files=[{"filename": "docs/a.md"}],
        events=[labeled("review-skip")],
        comments=[comment(SKIP)],
    )
    assert drive(monkeypatch, capsys, fake, event="pull_request")[0] == expected
