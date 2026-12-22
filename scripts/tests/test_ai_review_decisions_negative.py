"""Independent negative tests of the maintainer's decisions in ai-review (ADR 120, 121).

Written by a session other than the author of PR #212 (PRCAT 1.4, 17.11), without the
author's tests or helpers. Every case starts from the requirement and drives ``main()``
against a fake GitHub API and a fake model:

* only the maintainer (``xomtra-admin``) can acknowledge a risk (label ``risk-ack`` and a
  ``/risk-ack`` line) or skip the review (label ``review-skip`` and a ``/review-skip``
  line); the bot, the author, Renovate, an outsider or a fork cannot, by a label, a
  comment, an edit of the maintainer's comment, the PR description or a review,
* a decision is bound to the full head SHA; a new push ends it,
* on a strict PR (``security``, ``.github/``, ``scripts/``) a decision also needs the
  maintainer's approval of the head commit, and a skip passes only 24 h after it,
* what cannot be verified keeps the verdict (fail-closed),
* more than 5 decisions in a calendar month put a warning in the comment.

Gaps are ``xfail(strict=True)`` with the finding ID ``S212-n`` (ADR 120 point 4,
ADR 121 point 2): the author of the fix removes the marker in the commit of the fix and
changes nothing else in the test. ``mutate_ai_review_decisions.py`` next to this file is the
mutation check.
"""

import importlib.util
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
REPO = SCRIPTS.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("neg212_ai_review", SCRIPTS / "ai_review.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ai = _load()

HEAD = "a" * 40
OLD = "b" * 40
MD = "xomtra-admin"
BOT = "xomtra-bot"


def ts(delta: timedelta = timedelta(0)) -> str:
    # The time of the call, not of the import: the whole suite runs for minutes.
    return (datetime.now(UTC) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def high(file: str = "app/x.py", cls: str = "integrity", title: str = "t") -> dict[str, Any]:
    return {
        "severity": "high",
        "category": "security",
        "finding_class": cls,
        "file": file,
        "line": 3,
        "title": title,
        "detail": "d",
    }


ANSWER: dict[str, Any] = {
    "summary": "s",
    "verdict": "request_changes",
    "findings": [],
    "to_verify": [],
    "definition_of_done": [],
    "security_checklist": [],
}


def labeled(name: str, who: str, n: int, when: str | None = None) -> dict[str, Any]:
    return {
        "id": n,
        "event": "labeled",
        "label": {"name": name},
        "actor": {"login": who},
        "created_at": when or ts(),
    }


def comment(body: str, who: str = MD, edited: bool = False) -> dict[str, Any]:
    created = ts(-timedelta(minutes=5))
    return {
        "id": 1,
        "user": {"login": who},
        "body": body,
        "created_at": created,
        "updated_at": ts() if edited else created,
    }


def approval(
    who: str = MD, sha: str = HEAD, state: str = "APPROVED", age: timedelta = timedelta(hours=1)
) -> dict[str, Any]:
    return {"user": {"login": who}, "commit_id": sha, "state": state, "submitted_at": ts(-age)}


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


class Env:
    """A fake repository; every list is what the API would return for PR 7."""

    def __init__(self, **kw: Any) -> None:
        self.labels: list[str] = kw.get("labels", [])
        self.files: list[str] = kw.get("files", ["app/x.py"])
        self.events: list[Any] = kw.get("events", [])
        self.comments: list[Any] = kw.get("comments", [])
        self.reviews: list[Any] = kw.get("reviews", [])
        self.repo_events: list[Any] | None = kw.get("repo_events")
        self.body: str = kw.get("body", "")
        self.head: str = kw.get("head", HEAD)
        self.findings: list[Any] = kw.get("findings", [])
        self.check_runs: list[Any] = kw.get("check_runs", [])
        # the counts each run of the model left, by check run id (ADR 134 point 7B)
        self.notes: dict[int, str] = kw.get("notes", {})
        self.posted: list[str] = []
        self.model_calls = 0

    def pull(self) -> dict[str, Any]:
        return {
            "title": "t",
            "body": self.body,
            "labels": [{"name": n} for n in self.labels],
            "head": {"sha": self.head, "ref": "feature", "label": "o:feature"},
            "created_at": "2026-12-01T09:00:00Z",
            "base": {"ref": "main"},
            "user": {"login": BOT},
        }


def drive(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env: Env,
    event: tuple[str, dict[str, Any], Path] | None = None,
    *,
    crash_ok: bool = False,
):
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("PR_NUMBER", "7")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF", "o/r/.github/workflows/ai-review.yml@refs/pull/7/merge"
    )
    for name in (
        "GITHUB_STEP_SUMMARY",
        "XOMTRA_REVIEW_OFF",
        "GITHUB_EVENT_NAME",
        "GITHUB_EVENT_PATH",
    ):
        monkeypatch.delenv(name, raising=False)

    def page(items: Any, path: str) -> Any:
        if not isinstance(items, list):
            return items  # junk from the API, as it came
        n = int(re.search(r"[?&]page=(\d+)", path).group(1)) if "page=" in path else 1
        return items[(n - 1) * 100 : n * 100]

    def fake_github(  # noqa: PLR0911, PLR0912 - one branch per endpoint
        method: str, path: str, body: Any = None, accept: str | None = None
    ) -> Any:
        if accept and "diff" in accept:
            return "+x\n"
        if method in ("POST", "PATCH"):
            env.posted.append(body["body"])
            return None
        if "/pulls/7/files" in path:
            return page([{"filename": f} for f in env.files], path)
        if "/issues/7/events" in path:
            return page(env.events, path)
        if "/issues/7/comments" in path:
            return page(env.comments, path)
        if "/pulls/7/reviews" in path:
            return page(env.reviews, path)
        if "/pulls?" in path:  # no other pull request of the branch
            return []
        if "/issues/events" in path:
            items = env.repo_events if env.repo_events is not None else env.events[::-1]
            return page(items, path)
        if f"/commits/{env.head}/check-runs" in path:
            name = re.search(r"check_name=([^&]+)", path)
            runs = [r for r in env.check_runs if not name or r["name"] == name.group(1)]
            return {"total_count": len(runs), "check_runs": runs}
        if path.endswith("/pulls/7"):
            return env.pull()
        found = re.search(r"/check-runs/(\d+)/annotations", path)
        if found:  # the counts of a run of the model (a full run, MOST 6.4)
            counts = env.notes.get(int(found.group(1)))
            notes = [{"title": ai.STATE_TITLE, "message": counts}] if counts else []
            return with_key(notes, env.pull())
        found = re.search(r"/actions/runs/(\d+)(/jobs)?", path)
        if found:  # every run is one of this workflow for PR 7 into main
            if found.group(2):
                return {"jobs": [{"id": int(found.group(1)), "name": "ai-review"}]}
            return {
                "path": ".github/workflows/ai-review.yml",
                "pull_requests": [{"number": 7, "base": {"ref": "main"}}],
                "created_at": "2026-12-01T09:00:00Z",
                "head_branch": "feature",
            }
        raise AssertionError(f"unexpected call {method} {path}")

    def fake_review(_text: str) -> dict[str, Any]:
        env.model_calls += 1
        answer = ai.parse(json.dumps({**ANSWER, "findings": env.findings}))
        return {**answer, "model": "fake", "tokens": (1, 1)}

    monkeypatch.setattr(ai, "github", fake_github)
    # These tests count reviews, not their readers (ADR 143): test_ai_review_verdict_key.py.
    monkeypatch.setattr(ai, "reviews", lambda pr, diff, _n: fake_review(ai.prompt(pr, diff)))
    if event:
        name, payload, where = event
        where.write_text(json.dumps(payload))
        monkeypatch.setenv("GITHUB_EVENT_NAME", name)
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(where))
    try:
        status = ai.main()
    except (TypeError, AttributeError) as err:
        # Only where the API itself returns junk may the job end in an exception, and
        # only in the reading of that junk (it fails then too); anywhere else a crash
        # must fail the test, not pass as a refusal.
        if not crash_ok:
            raise
        status = 1
        print(f"crashed: {type(err).__name__}")
    return status, capsys.readouterr().out, "\n".join(env.posted)


REFUSALS = (
    "finding(s) of high severity",  # the finding still blocks
    "approval of this commit",  # strict PR without the maintainer's approval
    "re-run this job after",  # strict skip before 24 h
    "re-run the job",  # foreign review without a verdict
)


def blocked(result: tuple[int, str, str]) -> bool:
    """Status 1 through one of the intended refusals, never through a crash."""
    status, out, posted = result
    return status == 1 and any(r in out + posted for r in REFUSALS)


def ack(sha: str = HEAD, path: str = "app/x.py", cls: str = "integrity") -> str:
    return f"/risk-ack {sha} {path} {cls} ADR-121"


def skip(sha: str = HEAD) -> str:
    return f"/review-skip {sha} the API is down"


def ack_env(**kw: Any) -> Env:
    """A valid acknowledgement of one high finding on an ordinary PR; kw breaks one part."""
    base = {
        "labels": ["risk-ack"],
        "events": [labeled("risk-ack", MD, 1)],
        "comments": [comment(ack())],
        "findings": [high()],
    }
    return Env(**{**base, **kw})


def skip_env(**kw: Any) -> Env:
    base = {
        "labels": ["review-skip"],
        "events": [labeled("review-skip", MD, 1)],
        "comments": [comment(skip())],
    }
    return Env(**{**base, **kw})


# --- 1. the allowed exceptions work (else the forbidden cases prove nothing) ------------


def test_the_maintainer_acknowledges_a_high_finding(monkeypatch, capsys) -> None:
    status, _, posted = drive(monkeypatch, capsys, ack_env())
    assert status == 0
    assert "acknowledged risk (ADR-121)" in posted


def test_the_maintainer_skips_an_ordinary_pr_without_the_model(monkeypatch, capsys) -> None:
    env = skip_env(findings=[high()])
    status, _, posted = drive(monkeypatch, capsys, env)
    assert (status, env.model_calls) == (0, 0)
    assert "skipped the review" in posted


def test_without_a_decision_a_high_finding_fails(monkeypatch, capsys) -> None:
    status, out, _ = drive(monkeypatch, capsys, Env(findings=[high()]))
    assert status == 1
    assert "1 finding(s) of high severity" in out


# --- 2. nobody but the maintainer: label --------------------------------------------------

OTHERS = [BOT, "renovate[bot]", "github-actions[bot]", "outsider", "xomtra-admin2", ""]


@pytest.mark.parametrize("who", OTHERS)
def test_a_label_added_by_anyone_else_does_not_acknowledge(monkeypatch, capsys, who) -> None:
    env = ack_env(events=[labeled("risk-ack", who, 1)])
    status, out, posted = drive(monkeypatch, capsys, env)
    assert status == 1
    assert "was not added by the maintainer" in posted + out


@pytest.mark.parametrize("who", OTHERS)
def test_a_label_added_by_anyone_else_does_not_skip(monkeypatch, capsys, who) -> None:
    env = skip_env(events=[labeled("review-skip", who, 1)], findings=[high()])
    status, out, _ = drive(monkeypatch, capsys, env)
    assert (status, env.model_calls) == (1, 1)
    assert "review-skip has no effect" in out


def test_the_bot_re_adding_the_maintainers_label_takes_it_over(monkeypatch, capsys) -> None:
    events = [labeled("risk-ack", BOT, 3), labeled("risk-ack", MD, 1)]  # order of ids counts
    assert blocked(drive(monkeypatch, capsys, ack_env(events=events)))


def test_a_label_without_any_event_does_not_count(monkeypatch, capsys) -> None:
    assert blocked(drive(monkeypatch, capsys, ack_env(events=[])))


def test_the_maintainers_label_of_another_name_does_not_count(monkeypatch, capsys) -> None:
    env = ack_env(events=[labeled("risk-ack-old", MD, 1), labeled("security", MD, 2)])
    assert blocked(drive(monkeypatch, capsys, env))


# --- 3. nobody but the maintainer: the line -------------------------------------------


@pytest.mark.parametrize("who", OTHERS)
def test_a_line_written_by_anyone_else_does_not_count(monkeypatch, capsys, who) -> None:
    assert blocked(drive(monkeypatch, capsys, ack_env(comments=[comment(ack(), who)])))
    env = skip_env(comments=[comment(skip(), who)], findings=[high()])
    assert blocked(drive(monkeypatch, capsys, env))


def test_an_edited_comment_of_the_maintainer_does_not_count(monkeypatch, capsys) -> None:
    # Write access can edit anyone's comment; the API still names the maintainer.
    assert blocked(drive(monkeypatch, capsys, ack_env(comments=[comment(ack(), edited=True)])))
    env = skip_env(comments=[comment(skip(), edited=True)], findings=[high()])
    assert blocked(drive(monkeypatch, capsys, env))


def test_a_line_in_the_pr_description_does_not_count(monkeypatch, capsys) -> None:
    assert blocked(drive(monkeypatch, capsys, ack_env(comments=[], body=ack())))
    env = skip_env(comments=[], body=skip(), findings=[high()])
    assert blocked(drive(monkeypatch, capsys, env))


@pytest.mark.parametrize(
    "line",
    [
        ack(OLD),  # an older commit
        ack(HEAD[:12]),  # a short sha
        ack(HEAD.upper()),  # not the sha the API gives
        ack(HEAD + "0"),  # longer
        "> " + ack(),  # quoted
        "  " + ack(),  # indented
        "`" + ack() + "`",
        ack(path="app/y.py"),  # another file
        ack(path="app/x"),  # a prefix that is not a directory
        ack(path="app/x.py/"),
        ack(cls="confidentiality"),  # another class
        ack(cls="Integrity"),
        ack(cls="unclassified"),
        f"/risk-ack {HEAD} app/x.py integrity",  # no reference
        f"/RISK-ACK {HEAD} app/x.py integrity ADR-121",
    ],
)
def test_a_line_that_does_not_name_this_finding_does_not_acknowledge(monkeypatch, capsys, line):
    assert blocked(drive(monkeypatch, capsys, ack_env(comments=[comment(line)])))


@pytest.mark.parametrize(
    "line", [skip(OLD), skip(HEAD[:12]), "> " + skip(), f"/review-skip {HEAD}"]
)
def test_a_skip_line_that_does_not_name_this_commit_does_not_skip(monkeypatch, capsys, line):
    env = skip_env(comments=[comment(line)], findings=[high()])
    assert blocked(drive(monkeypatch, capsys, env))
    assert env.model_calls == 1


def test_a_new_push_ends_both_decisions(monkeypatch, capsys) -> None:
    newer = "c" * 40
    assert blocked(drive(monkeypatch, capsys, ack_env(head=newer)))
    assert blocked(drive(monkeypatch, capsys, skip_env(head=newer, findings=[high()])))


def test_a_finding_without_a_class_cannot_be_acknowledged(monkeypatch, capsys) -> None:
    finding = {k: v for k, v in high().items() if k != "finding_class"}
    env = ack_env(findings=[finding], comments=[comment(ack(cls="other"))])
    assert blocked(drive(monkeypatch, capsys, env))


def test_a_line_never_covers_a_directory(monkeypatch, capsys) -> None:
    for path in ("app/", "app", "./app/x.py", "*", "app/*"):
        env = ack_env(comments=[comment(ack(path=path))])
        assert blocked(drive(monkeypatch, capsys, env)), path


def test_an_acknowledgement_leaves_other_high_findings_blocking(monkeypatch, capsys) -> None:
    env = ack_env(findings=[high(), high(file="app/z.py")])
    status, out, _ = drive(monkeypatch, capsys, env)
    assert status == 1
    assert "1 finding(s) of high severity" in out


def test_one_line_acknowledges_one_finding(monkeypatch, capsys) -> None:
    # Docs: "one line per finding". Adding the label re-runs the model, which may report a
    # second high finding in the same file and class; the maintainer acknowledged one.
    env = ack_env(findings=[high(title="seen"), high(title="new")])
    assert blocked(drive(monkeypatch, capsys, env))


@pytest.mark.parametrize("ref", ["ADR-NNN", "ADR-<number>", "ADR-12", "ADR-1234", "http://x", "-"])
def test_the_reference_must_be_an_adr_or_a_https_link(monkeypatch, capsys, ref) -> None:
    line = f"/risk-ack {HEAD} app/x.py integrity {ref}"
    assert blocked(drive(monkeypatch, capsys, ack_env(comments=[comment(line)])))


def test_the_copied_template_line_does_not_acknowledge(monkeypatch, capsys) -> None:
    # The review prints ready-made lines; copied unchanged they must not count.
    _, _, posted = drive(monkeypatch, capsys, Env(findings=[high()]))
    line = next(x for x in posted.splitlines() if x.startswith("/risk-ack "))
    assert blocked(drive(monkeypatch, capsys, ack_env(comments=[comment(line)])))


# --- 4. fail-closed when the API cannot be read -----------------------------------------


@pytest.mark.parametrize("broken", ["events", "comments"])
@pytest.mark.parametrize("junk", [{"message": "Not Found"}, None, "x"])
def test_an_unreadable_record_keeps_the_verdict(monkeypatch, capsys, broken, junk) -> None:
    # Junk comments also break posting the review comment: the job then ends in an
    # exception, which fails it as well; the intended refusal is printed before that.
    for env in (ack_env(), skip_env(findings=[high()])):
        setattr(env, broken, junk)
        status, out, posted = drive(monkeypatch, capsys, env, crash_ok=True)
        assert status == 1
        assert "could not be verified" in posted + out


# --- 5. strict PRs (security, .github/, scripts/) -----------------------------------------

STRICT = [
    {"labels": ["risk-ack", "Security"]},
    {"files": [".github/workflows/ai-review.yml"]},
    {"files": ["scripts/ai_review.py"]},
]


@pytest.mark.parametrize("strict", STRICT)
@pytest.mark.parametrize(
    "reviews",
    [
        [],
        [approval(who=BOT)],
        [approval(sha=OLD)],
        [approval(state="COMMENTED")],
        [approval(), approval(state="CHANGES_REQUESTED")],
        [approval(state="DISMISSED")],
    ],
)
def test_a_strict_pr_needs_the_maintainers_approval_of_the_head(
    monkeypatch, capsys, strict, reviews
) -> None:
    env = ack_env(reviews=reviews, **strict)
    status, _, posted = drive(monkeypatch, capsys, env)
    assert status == 1
    assert "also needs the maintainer's approval" in posted


@pytest.mark.parametrize("strict", STRICT)
def test_a_strict_pr_with_approval_is_acknowledged(monkeypatch, capsys, strict) -> None:
    assert drive(monkeypatch, capsys, ack_env(reviews=[approval()], **strict))[0] == 0


def test_an_unreadable_file_list_counts_as_strict(monkeypatch, capsys) -> None:
    env = ack_env(files=None)  # the fake then fails on the file list
    env.files = None  # type: ignore[assignment]
    assert blocked(drive(monkeypatch, capsys, env))


@pytest.mark.parametrize(
    ("age", "reviews_status"),
    [(timedelta(hours=23, minutes=50), 1), (timedelta(hours=24, minutes=10), 0)],
)
def test_a_strict_skip_passes_only_24_hours_after_approval(
    monkeypatch, capsys, age, reviews_status
) -> None:
    env = skip_env(labels=["review-skip", "security"], reviews=[approval(age=age)])
    status, out, _ = drive(monkeypatch, capsys, env)
    assert (status, env.model_calls) == (reviews_status, 0)
    if status:
        assert "re-run this job after" in out


@pytest.mark.parametrize(
    "reviews",
    [[], *([approval(who=w, age=timedelta(days=3))] for w in (BOT, "renovate[bot]", "outsider"))],
)
def test_a_strict_skip_without_the_maintainers_approval_fails(monkeypatch, capsys, reviews):
    env = skip_env(labels=["review-skip", "security"], reviews=reviews)
    status, out, _ = drive(monkeypatch, capsys, env)
    assert status == 1
    assert "approval of this commit after the full checklist" in out


# --- 6. triggers and re-runs ------------------------------------------------------------

WORKFLOW = (REPO / ".github/workflows/ai-review.yml").read_text()


def test_editing_the_description_starts_no_review() -> None:
    # A text edit cannot turn the check green; the decisions live in comments, labels,
    # reviews and pushes, which all re-run the check.
    types = re.search(r"pull_request:\n\s+types: \[([^\]]*)\]", WORKFLOW).group(1)
    assert "edited" not in types
    assert {"labeled", "unlabeled", "synchronize"} <= {t.strip() for t in types.split(",")}


def test_a_pr_from_a_fork_fails_instead_of_skipping() -> None:
    # A skipped job counts as a passed required check: the only job-level condition is
    # the draft one, and the fork guard is a step that fails.
    job = WORKFLOW.split("\njobs:", 1)[1]
    job_if = re.findall(r"^    if: (.*)$", job, re.M)
    assert job_if == ["github.event.pull_request.draft == false"]
    guard = job.split("Pull requests from forks get no secrets", 1)[1].split("- uses:", 1)[0]
    assert "if: github.event.pull_request.head.repo.full_name != github.repository" in guard
    assert "exit 1" in guard


def test_the_job_has_no_condition_on_the_reviewer() -> None:
    # A skipped job counts as a passed required check.
    conditions = re.findall(r"^\s+if: (.*)$", WORKFLOW, re.M)
    assert conditions  # the fork and base-branch guards
    for condition in conditions:
        assert "github.event.review" not in condition, condition
        assert "actor" not in condition, condition


def review_event(who: str, tmp_path: Path, state: str = "commented"):
    payload = {
        "review": {"user": {"login": who}, "state": state},
        "pull_request": {"number": 7, "head": {"sha": HEAD}},
    }
    return ("pull_request_review", payload, tmp_path / "event.json")


def run(n: int, conclusion: str | None, minute: int, status: str = "completed") -> dict:
    """A check run ``ai-review`` of GitHub Actions on the head, ``minute`` after 12:00."""
    at = f"2026-12-01T12:{minute:02d}:00Z"
    return {
        "id": n,
        "name": "ai-review",
        "status": status,
        "conclusion": conclusion,
        "started_at": at,
        "completed_at": at if status == "completed" else None,
        "app": {"slug": "github-actions"},
        "details_url": f"https://github.com/o/r/actions/runs/{n}/job/{n}",
    }


@pytest.mark.parametrize("who", [BOT, "outsider", "renovate[bot]"])
@pytest.mark.parametrize("verdict", [("success", 0), ("failure", 1)])
def test_a_review_by_someone_else_keeps_the_last_verdict(
    monkeypatch, capsys, tmp_path, who, verdict
) -> None:
    # Anyone may review a public PR: no new model call, no new verdict. Only the verdict
    # of a full run of the model stands (ADR 134 point 7B).
    last, expected = verdict
    counts = "high=1 medium=0 low=0" if expected else "high=0 medium=0 low=0"
    env = Env(
        findings=[] if last == "failure" else [high()],
        check_runs=[run(1, last, 1)],
        notes={1: counts},
    )
    status, _, _ = drive(monkeypatch, capsys, env, review_event(who, tmp_path))
    assert (status, env.model_calls) == (expected, 0)


@pytest.mark.parametrize("runs", [[], [run(1, "cancelled", 1)], [run(1, None, 1, "in_progress")]])
def test_a_review_by_someone_else_without_a_verdict_fails(monkeypatch, capsys, tmp_path, runs):
    # Nothing finished on the head: no model call and no green check.
    env = Env(findings=[], check_runs=runs)
    status, out, _ = drive(monkeypatch, capsys, env, review_event("outsider", tmp_path))
    assert (status, env.model_calls) == (1, 0)
    assert "re-run the job" in out


def test_a_review_by_the_maintainer_reviews_again(monkeypatch, capsys, tmp_path) -> None:
    env = Env(findings=[high()], check_runs=[run(1, "success", 1)])
    assert blocked(drive(monkeypatch, capsys, env, review_event(MD, tmp_path, "approved")))
    assert env.model_calls == 1


@pytest.mark.parametrize(
    "other",
    [
        {**run(1, "success", 5), "app": {"slug": "some-app"}},  # not GitHub Actions
        {**run(1, "success", 5), "name": "ai-review-x"},
    ],
)
def test_only_a_verdict_of_github_actions_stands(monkeypatch, capsys, tmp_path, other) -> None:
    env = Env(
        findings=[high()],
        check_runs=[run(2, "failure", 1), other],
        notes={2: "high=1 medium=0 low=0"},
    )
    status, out, _ = drive(monkeypatch, capsys, env, review_event("outsider", tmp_path))
    assert status == 1
    assert "the verdict of run 2 stands" in out


@pytest.mark.parametrize(
    "newer",
    [run(2, "cancelled", 5), run(2, None, 5, "in_progress"), run(2, None, 5, "queued")],
)
def test_a_review_by_someone_else_cannot_restore_an_older_green(
    monkeypatch, capsys, tmp_path, newer
) -> None:
    # 12:01 green; 12:05 the maintainer removes risk-ack and a new run starts; an
    # outsider reviews before it ends. The green of 12:01 must not come back.
    env = Env(findings=[high()], check_runs=[run(1, "success", 1), newer])
    assert blocked(drive(monkeypatch, capsys, env, review_event("outsider", tmp_path)))


def test_a_run_for_another_commit_than_the_api_head_fails(monkeypatch, capsys, tmp_path):
    # The maintainer skipped HEAD; this run's check is attached to OLD.
    event = ("pull_request", {"pull_request": {"number": 7, "head": {"sha": OLD}}}, tmp_path / "e")
    status, _, _ = drive(monkeypatch, capsys, skip_env(), event)
    assert status == 1


# --- 7. monthly limit (ADR 121 point 10) -------------------------------------------------


def month_events(n: int, who: str = MD, noise: int = 0) -> list[Any]:
    """Repository issue events, newest first: ``n`` labels in the first quarter of the
    month so far, ``noise`` other events in its second half, one label of last month."""
    now = datetime.now(UTC)
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    span = max((now - first).total_seconds(), 60.0)

    def at(seconds: float) -> str:
        return (first + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    out = [
        {**labeled("risk-ack", BOT, 10_000 + i), "event": "referenced"}
        | {"created_at": at(span * (0.5 + 0.49 * i / max(noise, 1)))}
        for i in range(noise)
    ]
    out += [
        labeled("review-skip" if i % 2 else "risk-ack", who, i, at(1 + span * i / (4 * n)))
        for i in range(n)
    ]
    out.sort(key=lambda e: e["created_at"], reverse=True)
    out.append(labeled("risk-ack", MD, -1, at(-2 * 86400)))
    return out


@pytest.mark.parametrize(("n", "warned"), [(5, False), (6, True)])
def test_the_monthly_warning_after_five(monkeypatch, capsys, n, warned) -> None:
    status, _, posted = drive(monkeypatch, capsys, ack_env(repo_events=month_events(n)))
    assert status == 0
    assert ("6 acknowledgements and skips this month" in posted) is warned


def test_decisions_by_others_do_not_count_toward_the_limit(monkeypatch, capsys) -> None:
    _, _, posted = drive(monkeypatch, capsys, ack_env(repo_events=month_events(9, who=BOT)))
    assert "this month" not in posted


def test_the_monthly_count_sees_the_whole_month(monkeypatch, capsys) -> None:
    env = ack_env(repo_events=month_events(6, noise=1200))
    _, _, posted = drive(monkeypatch, capsys, env)
    assert "6 acknowledgements and skips this month" in posted


def test_a_skip_shows_the_monthly_warning(monkeypatch, capsys) -> None:
    _, _, posted = drive(monkeypatch, capsys, skip_env(repo_events=month_events(6)))
    assert "acknowledgements and skips this month" in posted


def test_an_unreadable_monthly_count_does_not_fail_the_check(monkeypatch, capsys) -> None:
    status, out, _ = drive(monkeypatch, capsys, ack_env(repo_events=[{"created_at": "x"}]))
    assert status == 0
    assert "monthly count could not be read" in out
