"""The maintainer's decisions in the AI review (ADR 120, 121; PRCAT 6.4).

Written by the author of the change; the independent negative tests come from another
session (ADR 104). Every case drives ``main()`` against a fake GitHub API.
"""

from __future__ import annotations

import importlib.util
import json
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
        self.posted: list[str] = []

    def __call__(  # noqa: PLR0911 - one answer per endpoint
        self, method: str, path: str, body: Any = None, accept: str | None = None
    ) -> Any:
        page = int(path.rsplit("page=", 1)[1].split("&", maxsplit=1)[0]) if "page=" in path else 1
        if accept and "diff" in accept:
            return "+x\n"
        if "/issues/events" in path:
            return self.events if page == 1 else []
        if path.endswith(("/events?per_page=100&page=1", "/events?per_page=100&page=2")):
            return self.events if page == 1 else []
        if "/comments" in path:
            if method == "GET":
                return self.comments if page == 1 else []
            self.posted.append(body["body"])
            return None
        if "/check-runs?" in path:
            return {"check_runs": self.runs}
        if "/reviews" in path:
            return self.reviews if page == 1 else []
        if "/files" in path:
            return self.files if page == 1 else []
        return {
            "title": "t",
            "body": "",
            "labels": [{"name": n} for n in self.labels],
            "head": {"sha": HEAD},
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
    monkeypatch.setattr(ai, "review", fake_review)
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
    }


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([run(1, "success", "2026-12-01T10:00:00Z")], 0),
        ([run(1, "success", "2026-12-01T10:00:00Z"), run(2, "failure", "2026-12-01T11:00:00Z")], 1),
        (
            [
                run(1, "failure", "2026-12-01T10:00:00Z"),
                run(2, "cancelled", "2026-12-01T11:00:00Z"),
            ],
            1,
        ),
        (
            [
                run(1, "failure", "2026-12-01T10:00:00Z"),
                run(2, "success", "2026-12-01T11:00:00Z", "other-app"),
            ],
            1,
        ),
    ],
)
def test_a_review_by_another_account_keeps_the_last_verdict(
    monkeypatch, capsys, tmp_path, runs, expected
) -> None:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"review": {"user": {"login": "someone"}}}))
    fake = Fake(runs=runs)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    findings = [] if expected else [high()]  # the model would answer the opposite
    status, _, calls = drive(monkeypatch, capsys, fake, findings, event="pull_request_review")
    assert status == expected
    assert not calls


def test_a_review_of_the_maintainer_reviews(monkeypatch, capsys, tmp_path) -> None:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"review": {"user": {"login": "xomtra-admin"}}}))
    fake = Fake(runs=[run(1, "success", "2026-12-01T10:00:00Z")])
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    _, _, calls = drive(monkeypatch, capsys, fake, [high()], event="pull_request_review")
    assert calls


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
