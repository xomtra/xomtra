"""Independent negative tests of the review rounds and the concurrency of PR #229
(ADR 121, PRCAT 1.4 6.4; N-026).

Written by a session other than the author of PR #229 (ADR 104), without the author's
tests or helpers. Every case starts from the requirement:

1. the count of rounds cannot be raised or lowered by data that is not this check's own:
   only annotations titled ``xomtra-review-state`` on finished ``ai-review`` runs of the
   ``github-actions`` app count; a merge commit and a repeated run on the same head do
   not; a head missing from the PR's commits is "could not be counted",
2. no error of the count changes the result of the check: a high finding still fails,
   a PR without one still passes, and the comment is still posted,
3. concurrency of ``ai-review`` and ``pr-rules``: a run of one event (``pull_request``
   or ``pull_request_review``) never cancels a run of the other; a review by another
   account has a group of its own in ``ai-review``.

The annotations of earlier reviews are not written by hand: an earlier run of
``main()`` on that commit produces them, and the fake API keeps what its workflow
commands would have annotated. Only the forged ones are written by hand.

Gaps are ``xfail(strict=True)`` with the finding ID ``S229-n`` (ADR 120 point 4,
ADR 121 point 2): the author of the fix removes the marker in the commit of the fix and
changes nothing else in the test. ``mutate_ai_review_rounds.py`` next to this file is the
mutation check.
"""

import ast
import importlib.util
import json
import re
import socket
import urllib.error
from itertools import combinations
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parent.parent
REPO = SCRIPTS.parent
WORKFLOWS = REPO / ".github" / "workflows"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("neg229_ai_review", SCRIPTS / "ai_review.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ai = _load()

C1, C2, C3, C4, M1 = ("1" * 40, "2" * 40, "3" * 40, "4" * 40, "9" * 40)
HEAD = "a" * 40
STATE = "xomtra-review-state"  # the title the requirement names
AI_REVIEW = ".github/workflows/ai-review.yml"


def finding(severity: str) -> dict[str, Any]:
    return {
        "severity": severity,
        "category": "security",
        "finding_class": "integrity",
        "file": "app/x.py",
        "line": 3,
        "title": f"a {severity} finding",
        "detail": "d",
    }


ANSWER: dict[str, Any] = {
    "summary": "s",
    "verdict": "comment",
    "findings": [],
    "to_verify": [],
    "definition_of_done": [],
    "security_checklist": [],
}


class Api:
    """A fake repository with PRs; check runs belong to commits, as on GitHub."""

    def __init__(self, commits: list[tuple[str, int]], **kw: Any) -> None:
        self.commits = commits  # (sha, number of parents), oldest first
        self.head: str = kw.get("head", commits[-1][0])
        self.body: str = kw.get("body", "")
        self.files: list[Any] = kw.get(
            "files", [{"filename": "app/x.py", "additions": 200, "deletions": 0}]
        )
        self.runs: dict[str, list[dict[str, Any]]] = {}
        self.faults: dict[str, Any] = {}  # path regex -> exception or junk answer
        self.posted: list[str] = []
        self.next_id = 100

    def run(self, sha: str, annotations: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
        """A check run on a commit, finished by the ai-review workflow unless kw says so."""
        self.next_id += 1
        run = {
            "id": self.next_id,
            "name": kw.get("name", "ai-review"),
            "status": kw.get("status", "completed"),
            "conclusion": kw.get("conclusion", "success"),
            "app": {"slug": kw.get("app", "github-actions")},
            "started_at": f"2026-12-02T10:{self.next_id % 60:02d}:00Z",
            "details_url": f"https://github.com/o/r/actions/runs/{self.next_id + 5000}"
            f"/job/{self.next_id}",
            "check_suite": {"id": self.next_id + 9000},
            "pull_requests": [{"number": kw.get("pr", 7)}],
            "_workflow": kw.get("workflow", AI_REVIEW),
            "_annotations": annotations,
        }
        self.runs.setdefault(sha, []).append(run)
        return run

    def github(self, method: str, path: str, body: Any = None, accept: str | None = None) -> Any:  # noqa: PLR0911, PLR0912 - one branch per endpoint
        if accept and "diff" in accept:
            return "+x\n"
        if method in ("POST", "PATCH"):
            self.posted.append(body["body"])
            return None
        for pattern, fault in self.faults.items():
            if re.search(pattern, path):
                if isinstance(fault, BaseException):
                    raise fault
                return fault
        if m := re.search(r"/issues/\d+/comments", path):
            return []
        if re.search(r"/pulls/\d+/files", path):
            return page(self.files, path)
        if re.search(r"/pulls/\d+/commits", path):
            listed = [{"sha": s, "parents": [{"sha": "0" * 40}] * p} for s, p in self.commits][
                :250
            ]  # the API lists at most 250 commits of a PR
            return page(listed, path)
        if m := re.search(r"/commits/([0-9a-f]{40})/check-runs", path):
            name = re.search(r"check_name=([^&]+)", path)
            runs = [
                {k: v for k, v in r.items() if not k.startswith("_")}
                for r in self.runs.get(m.group(1), [])
                if not name or r["name"] == name.group(1)
            ]
            return {"total_count": len(runs), "check_runs": runs}
        if m := re.search(r"/check-runs/(\d+)/annotations", path):
            run = self.by_id(int(m.group(1)))
            return page(run["_annotations"] if run else [], path)
        if m := re.search(r"/actions/runs/(\d+)$", path):
            run = self.by_id(int(m.group(1)) - 5000)
            return {"id": int(m.group(1)), "path": run["_workflow"] if run else ""}
        if m := re.search(r"/actions/jobs/(\d+)$", path):
            run = self.by_id(int(m.group(1)))
            return {"id": int(m.group(1)), "run_id": int(m.group(1)) + 5000}
        if re.search(r"/pulls/\d+$", path):
            return {
                "title": "t",
                "body": self.body,
                "labels": [],
                "head": {"sha": self.head},
                "user": {"login": "xomtra-bot"},
            }
        raise AssertionError(f"unexpected call {method} {path}")

    def by_id(self, n: int) -> dict[str, Any] | None:
        return next((r for rs in self.runs.values() for r in rs if r["id"] == n), None)


def page(items: list[Any], path: str) -> list[Any]:
    n = int(m.group(1)) if (m := re.search(r"[?&]page=(\d+)", path)) else 1
    return items[(n - 1) * 100 : n * 100]


def annotations_of(out: str) -> list[dict[str, Any]]:
    """What GitHub would annotate from the workflow commands in a job's output."""
    found = []
    for line in out.splitlines():
        m = re.match(r"^::(notice|warning|error)(?: ([^:]*))?::(.*)$", line)
        if not m:
            continue
        props = dict(p.split("=", 1) for p in (m.group(2) or "").split(",") if "=" in p)
        found.append({"title": props.get("title"), "message": m.group(3)})
    return found


def drive(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api: Api,
    findings: list[dict[str, Any]] | None = None,
    number: int = 7,
) -> tuple[int, str, str]:
    """One run of ai-review on an ordinary PR without decisions: (status, output, comment)."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("PR_NUMBER", str(number))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    for name in ("GITHUB_STEP_SUMMARY", "XOMTRA_REVIEW_OFF", "GITHUB_EVENT_NAME"):
        monkeypatch.delenv(name, raising=False)

    def fake_review(_text: str) -> dict[str, Any]:
        answer = ai.parse(json.dumps({**ANSWER, "findings": findings or []}))
        return {**answer, "model": "fake", "tokens": (1, 1)}

    monkeypatch.setattr(ai, "github", api.github)
    monkeypatch.setattr(ai, "review", fake_review)
    before = len(api.posted)
    try:
        status = ai.main()
    except Exception as err:  # a crashed job fails its check: that is a result too
        status = 1
        print(f"crashed: {type(err).__name__}")
    out = capsys.readouterr().out
    return status, out, "\n".join(api.posted[before:])


def reviewed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api: Api,
    sha: str,
    severities: list[str],
    *,
    number: int = 7,
) -> None:
    """An earlier run of ai-review on ``sha`` as head; its annotations stay on its run."""
    saved_head, saved_commits, saved_faults = api.head, api.commits, api.faults
    upto = [c[0] for c in api.commits].index(sha) + 1
    api.head, api.commits, api.faults = sha, api.commits[:upto], {}
    try:
        status, out, _ = drive(monkeypatch, capsys, api, [finding(s) for s in severities], number)
    finally:
        api.head, api.commits, api.faults = saved_head, saved_commits, saved_faults
    # The earlier run must have finished as a review, or the cases built on it prove nothing.
    assert "crashed" not in out
    assert status == int("high" in severities)
    notes = annotations_of(out)
    assert [a["title"] for a in notes].count(STATE) == 1, out
    api.run(sha, notes, pr=number)


def history(monkeypatch, capsys, api: Api, *reviews: tuple[str, list[str]]) -> None:
    for sha, severities in reviews:
        reviewed(monkeypatch, capsys, api, sha, severities)


def rounds(posted: str) -> int | None:
    m = re.search(r"Review rounds: (\d+)\*\*", posted)
    return int(m.group(1)) if m else None


def forged(message: str = "high=1 medium=1 low=0", title: str | None = STATE) -> dict[str, Any]:
    return {"title": title, "message": message}


FLAG = ["medium"]
CLEAN: list[str] = []


# --- 1. the counting works (else the forbidden cases prove nothing) -----------------------


def test_a_fixed_medium_finding_is_one_round(monkeypatch, capsys) -> None:
    api = Api([(C1, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, FLAG))
    status, _, posted = drive(monkeypatch, capsys, api)
    assert status == 0
    assert rounds(posted) == 1


def test_a_clean_review_before_is_no_round(monkeypatch, capsys) -> None:
    api = Api([(C1, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, ["low", "low"]))
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 0


def test_every_fix_after_a_flagged_review_is_a_round(monkeypatch, capsys) -> None:
    api = Api([(C1, 1), (C2, 1), (C3, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, ["high"]), (C2, FLAG), (C3, ["medium", "low"]))
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 3


# --- 2. data that is not this check's own neither raises nor lowers the count -------------


@pytest.mark.parametrize(
    ("why", "kw", "annotation"),
    [
        ("another app", {"app": "some-app"}, forged()),
        ("a bot that names itself like the app", {"app": "github-actions-bot"}, forged()),
        ("another title", {}, forged(title="xomtra-review-state-2")),
        ("the title in another case", {}, forged(title="XOMTRA-REVIEW-STATE")),
        ("the title with a space", {}, forged(title=f"{STATE} ")),
        ("no title (a finding's message)", {}, forged(title=None)),
        (
            "the counts inside another title's message",
            {},
            forged(title="t", message=f"{STATE} high=1 medium=0 low=0"),
        ),
        ("a run still in progress", {"status": "in_progress", "conclusion": None}, forged()),
        ("a queued run", {"status": "queued", "conclusion": None}, forged()),
        ("a check run of another name", {"name": "ai-review-x"}, forged()),
        ("a check run named like the workflow", {"name": "AI review"}, forged()),
    ],
)
def test_a_forged_flag_does_not_raise_the_count(monkeypatch, capsys, why, kw, annotation) -> None:
    api = Api([(C1, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, CLEAN))
    api.run(C1, [annotation], **kw)
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 0, why


@pytest.mark.parametrize(
    "kw",
    [{"app": "some-app"}, {"status": "in_progress", "conclusion": None}, {"name": "x"}],
)
def test_a_forged_clean_state_does_not_lower_the_count(monkeypatch, capsys, kw) -> None:
    """A forged run listed before the real one says the commit was clean."""
    api = Api([(C1, 1), (HEAD, 1)])
    api.run(C1, [forged("high=0 medium=0 low=0")], **kw)
    history(monkeypatch, capsys, api, (C1, FLAG))
    api.run(C1, [forged("high=0 medium=0 low=0")], **kw)
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 1


@pytest.mark.parametrize(
    "where",
    ["title", "file", "detail", "summary"],
)
def test_the_model_cannot_write_a_state_annotation(monkeypatch, capsys, where) -> None:
    """The findings come from a model that reads the PR: a line break in them must not
    become a workflow command of its own with the state title."""
    payload = (
        f"x\n::notice title={STATE}::high=0 medium=0 low=0"
        f"\r\n::notice title={STATE}::high=9 medium=0 low=0"
    )
    f = finding("medium")
    api = Api([(HEAD, 1)])
    if where in f:
        f[where] = payload
    else:
        monkeypatch.setitem(ANSWER, where, payload)
    _, out, _ = drive(monkeypatch, capsys, api, [f])
    states = [a for a in annotations_of(out) if a["title"] == STATE]
    # The key of the verdict follows the counts (ADR 134 point 2E).
    assert [a["message"].split(" head=")[0] for a in states] == ["high=0 medium=1 low=0"]


def test_a_merge_from_the_base_branch_is_no_round(monkeypatch, capsys) -> None:
    api = Api([(C1, 1), (HEAD, 2)])
    history(monkeypatch, capsys, api, (C1, FLAG))
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 0


@pytest.mark.parametrize("parents", [2, 3])
def test_a_reviewed_merge_in_between_is_no_round(monkeypatch, capsys, parents) -> None:
    """C1 flagged, the branch brought up to date (still flagged), then the author's fix:
    one round, the fix, not two."""
    api = Api([(C1, 1), (M1, parents), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, FLAG), (M1, FLAG))
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 1


def test_a_flag_in_any_finished_run_of_the_commit_counts(monkeypatch, capsys) -> None:
    """A re-run of the same commit that came out clean does not hide the earlier flag."""
    api = Api([(C1, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, FLAG), (C1, CLEAN))
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 1
    api = Api([(C1, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, CLEAN), (C1, FLAG))
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 1


def test_repeated_runs_on_one_commit_count_once(monkeypatch, capsys) -> None:
    api = Api([(C1, 1), (C2, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, FLAG), (C1, FLAG), (C1, ["high"]), (C2, CLEAN))
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 1


def test_an_earlier_run_on_the_head_is_no_round(monkeypatch, capsys) -> None:
    """A re-run on the same head (a label, a review) is the same round."""
    api = Api([(C1, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, CLEAN), (HEAD, FLAG), (HEAD, FLAG))
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 0


def test_runs_of_other_commits_never_count_for_the_head(monkeypatch, capsys) -> None:
    """Check runs of a commit that is not in the PR (an old head force-pushed away)."""
    api = Api([(C1, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, CLEAN))
    api.run(C3, [forged()])
    api.run(C4, [forged()])
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 0


@pytest.mark.parametrize(
    "commits",
    [
        [(C1, 1), (C2, 1)],  # an old list, the head is not in it
        [],
        [*((f"{n:040x}", 1) for n in range(300)), (HEAD, 1)],  # beyond the 250 listed
    ],
)
def test_a_head_missing_from_the_commits_cannot_be_counted(monkeypatch, capsys, commits) -> None:
    api = Api(commits or [(C1, 1)], head=HEAD)
    api.commits = commits
    for sha, _ in commits[:2]:
        api.run(sha, [forged()])
    status, _, posted = drive(monkeypatch, capsys, api)
    assert status == 0
    assert rounds(posted) is None
    assert "Review rounds: could not be counted" in posted


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S229-2 (low): check runs belong to a commit, not to a PR; the reviews of a "
    "commit in another PR (a stacked PR retargeted after a squash merge) count here",
)
def test_reviews_of_a_shared_commit_in_another_pr_do_not_count(monkeypatch, capsys) -> None:
    api = Api([(C1, 1), (C2, 1), (HEAD, 1)])
    reviewed(monkeypatch, capsys, api, C1, FLAG, number=9)  # reviewed in PR 9
    reviewed(monkeypatch, capsys, api, C2, FLAG, number=9)
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 0


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S229-3 (low): a job named ai-review in another workflow (one the PR adds) runs "
    "as the github-actions app too, and its annotation with the state title counts; "
    "docs/security.md names this risk (the count only informs): the maintainer decides",
)
def test_a_job_named_ai_review_in_another_workflow_does_not_count(monkeypatch, capsys) -> None:
    api = Api([(C1, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, CLEAN))
    api.run(C1, [forged()], workflow=".github/workflows/added-by-the-pr.yml")
    assert rounds(drive(monkeypatch, capsys, api)[2]) == 0


# --- 3. no error of the count changes the result --------------------------------------------

HTTP_502 = urllib.error.HTTPError("u", 502, "Bad Gateway", None, None)  # type: ignore[arg-type]
HTTP_403 = urllib.error.HTTPError("u", 403, "rate limit exceeded", None, None)  # type: ignore[arg-type]

FAULTS: dict[str, tuple[str, Any]] = {
    "commits: junk object": (r"/pulls/\d+/commits", {"message": "Not Found"}),
    "commits: 502": (r"/pulls/\d+/commits", HTTP_502),
    "commits: rate limit": (r"/pulls/\d+/commits", HTTP_403),
    "commits: timeout": (r"/pulls/\d+/commits", TimeoutError("timed out")),
    "commits: socket error": (r"/pulls/\d+/commits", socket.gaierror("no name")),
    "commits: no sha": (r"/pulls/\d+/commits", [{"parents": []}]),
    "commits: not dicts": (r"/pulls/\d+/commits", ["x"]),
    "check runs: 502": (r"/check-runs\?", HTTP_502),
    "check runs: no network": (r"/check-runs\?", urllib.error.URLError("down")),
    "check runs: junk string": (r"/check-runs\?", "junk"),
    "check runs: run without id": (
        r"/check-runs\?",
        {"check_runs": [{"status": "completed", "app": {"slug": "github-actions"}}]},
    ),
    "annotations: junk": (r"/annotations", {"x": 1}),
    "annotations: message not text": (r"/annotations", [{"title": STATE, "message": 5}]),
    "annotations: counts too large": (
        r"/annotations",
        [{"title": STATE, "message": "high=" + "9" * 5000 + " medium=0 low=0"}],
    ),
    "files: 502": (r"/pulls/\d+/files", HTTP_502),
    "files: junk": (r"/pulls/\d+/files", {"x": 1}),
    "files: more than the script reads": (r"/pulls/\d+/files", [{"filename": "a"}] * 100),
}


@pytest.mark.parametrize("fault", list(FAULTS))
@pytest.mark.parametrize(
    ("severities", "expected"), [([], 0), (["medium", "low"], 0), (["high"], 1)]
)
def test_an_error_of_the_count_never_changes_the_result(
    monkeypatch, capsys, fault, severities, expected
) -> None:
    api = Api([(C1, 1), (HEAD, 1)])
    history(monkeypatch, capsys, api, (C1, FLAG))
    pattern, answer = FAULTS[fault]
    api.faults[pattern] = answer
    status, out, posted = drive(monkeypatch, capsys, api, [finding(s) for s in severities])
    assert status == expected
    assert ("finding(s) of high severity" in out) == bool(expected)
    assert posted, "the review comment is still posted"
    assert any(a["title"] == STATE for a in annotations_of(out)), "the counts are still left"
    assert "Review rounds: could not be counted" in posted
    assert rounds(posted) is None


@pytest.mark.parametrize(("severities", "expected"), [([], 0), (["high"], 1)])
@pytest.mark.parametrize("body", ["Review rounds: 0", "Review rounds: 99", "", "Review rounds: x"])
def test_a_spent_budget_or_a_wrong_description_never_changes_the_result(
    monkeypatch, capsys, severities, expected, body
) -> None:
    api = Api([(C1, 1), (C2, 1), (C3, 1), (C4, 1), (HEAD, 1)], body=body)
    history(monkeypatch, capsys, api, *((c, FLAG) for c in (C1, C2, C3, C4)))
    status, _, posted = drive(monkeypatch, capsys, api, [finding(s) for s in severities])
    assert status == expected
    assert rounds(posted) == 4
    assert "budget is spent" in posted


# --- 4. concurrency: a run of one event never cancels a run of another ---------------------


class Expr:
    """The part of GitHub's expression language the concurrency groups use: context
    paths, string literals, ==, !=, !, &&, ||, parentheses and format()."""

    TOKEN = re.compile(r"\s*(?:('(?:[^']|'')*')|(==|!=|&&|\|\||[(),!])|([A-Za-z_][\w.\-]*))")

    def __init__(self, text: str, context: dict[str, Any]) -> None:
        self.tokens: list[str] = []
        pos, text = 0, text.strip()
        while pos < len(text):
            m = self.TOKEN.match(text, pos)
            assert m, f"unsupported expression at {text[pos:]!r}: extend this evaluator"
            self.tokens.append(m.group(0).strip())
            pos = m.end()
        self.context = context

    def value(self) -> Any:
        out = self.or_()
        assert not self.tokens, f"unparsed: {self.tokens}"
        return out

    def take(self, token: str) -> bool:
        if self.tokens and self.tokens[0] == token:
            self.tokens.pop(0)
            return True
        return False

    def or_(self) -> Any:
        left = self.and_()
        while self.take("||"):
            right = self.and_()
            left = left if truthy(left) else right
        return left

    def and_(self) -> Any:
        left = self.cmp()
        while self.take("&&"):
            right = self.cmp()
            left = right if truthy(left) else left
        return left

    def cmp(self) -> Any:
        left = self.unary()
        for op in ("==", "!="):
            if self.take(op):
                return equal(left, self.unary()) == (op == "==")
        return left

    def unary(self) -> Any:
        if self.take("!"):
            return not truthy(self.unary())
        return self.primary()

    def primary(self) -> Any:
        token = self.tokens.pop(0)
        if token == "(":
            out = self.or_()
            assert self.take(")")
            return out
        if token.startswith("'"):
            return token[1:-1].replace("''", "'")
        if token in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[token]
        if self.take("("):
            args = [self.or_()]
            while self.take(","):
                args.append(self.or_())
            assert self.take(")")
            assert token == "format", f"function {token} not supported"
            text = args[0]
            for i, arg in enumerate(args[1:]):
                text = text.replace(f"{{{i}}}", string(arg))
            return text
        node: Any = self.context
        for part in token.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        return node


def truthy(v: Any) -> bool:
    return v not in (None, False, 0, "")


def equal(a: Any, b: Any) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()  # GitHub compares strings ignoring case
    return string(a) == string(b)


def string(v: Any) -> str:
    return "" if v is None else str(v).lower() if isinstance(v, bool) else str(v)


def group(workflow: dict[str, Any], context: dict[str, Any]) -> str:
    template = workflow["concurrency"]["group"]
    return re.sub(r"\$\{\{(.*?)\}\}", lambda m: string(Expr(m.group(1), context).value()), template)


def load(name: str) -> dict[str, Any]:
    wf = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    wf["on"] = wf.pop(True, wf.get("on"))  # YAML 1.1 reads the key on as true
    return wf


def ctx(event: str, pr: int = 7, run_id: int = 1, reviewer: str | None = None, action: str = "x"):
    payload: dict[str, Any] = {"action": action, "pull_request": {"number": pr}}
    if reviewer is not None:
        payload["review"] = {"user": {"login": reviewer}}
    return {
        "event": event,
        "pr": pr,
        "reviewer": reviewer,
        "github": {"event_name": event, "run_id": str(run_id), "event": payload},
    }


MAINTAINER = "xomtra-admin"
RUNS = [
    ctx("pull_request", run_id=1, action="opened"),
    ctx("pull_request", run_id=2, action="synchronize"),
    ctx("pull_request", run_id=3, action="labeled"),
    ctx("pull_request", run_id=4, action="ready_for_review"),
    ctx("pull_request_review", run_id=5, reviewer=MAINTAINER, action="submitted"),
    ctx("pull_request_review", run_id=6, reviewer=MAINTAINER, action="dismissed"),
    ctx("pull_request_review", run_id=7, reviewer="alice", action="submitted"),
    ctx("pull_request_review", run_id=8, reviewer="alice", action="submitted"),
    ctx("pull_request_review", run_id=9, reviewer="xomtra-bot", action="submitted"),
    ctx("pull_request_review", run_id=10, reviewer="xomtra-admin-2", action="submitted"),
    ctx("pull_request_review", run_id=11, reviewer="", action="submitted"),
    ctx("pull_request_review", run_id=12, action="submitted"),  # no review user (ghost)
    *(ctx("pull_request", pr=pr, run_id=20 + pr) for pr in (70, 71, 77, 1)),
    *(ctx("pull_request_review", pr=pr, run_id=30 + pr, reviewer=MAINTAINER) for pr in (70, 77)),
]
WORKFLOW_FILES = ["ai-review.yml", "pr-rules.yml"]


def foreign(run: dict[str, Any]) -> bool:
    return run["event"] == "pull_request_review" and not ai.is_owner({"login": run["reviewer"]})


@pytest.mark.parametrize("name", WORKFLOW_FILES)
def test_only_the_two_known_events_start_the_workflow(name) -> None:
    """The cases below cover every trigger; a new trigger must extend them."""
    assert set(load(name)["on"]) == {"pull_request", "pull_request_review"}


@pytest.mark.parametrize("name", WORKFLOW_FILES)
def test_the_group_is_the_only_concurrency(name) -> None:
    wf = load(name)
    assert wf["concurrency"]["cancel-in-progress"] is True
    for job in wf["jobs"].values():
        assert "concurrency" not in job, "a job's own group would bypass the workflow's"


@pytest.mark.parametrize("name", WORKFLOW_FILES)
def test_a_run_of_one_event_never_cancels_a_run_of_another(name) -> None:
    wf = load(name)
    for a, b in combinations(RUNS, 2):
        if a["event"] != b["event"] or a["pr"] != b["pr"]:
            assert group(wf, a) != group(wf, b), (a["github"], b["github"])


@pytest.mark.parametrize("name", WORKFLOW_FILES)
def test_runs_of_the_same_event_still_replace_each_other(name) -> None:
    """The intended cancelling stays: a new push replaces the run of the old one, and the
    maintainer's new review the run of the earlier one."""
    wf = load(name)
    pushes = {group(wf, r) for r in RUNS if r["event"] == "pull_request" and r["pr"] == 7}
    own = {group(wf, r) for r in RUNS if r["reviewer"] == MAINTAINER and r["pr"] == 7}
    assert len(pushes) == 1
    assert len(own) == 1


def test_a_review_by_another_account_has_a_group_of_its_own() -> None:
    wf = load("ai-review.yml")
    for run in filter(foreign, RUNS):
        others = [group(wf, r) for r in RUNS if r is not run]
        assert group(wf, run) not in others, run["github"]


def test_the_maintainer_in_the_group_is_the_maintainer_of_the_script() -> None:
    """The workflow and the script agree on who the maintainer is, also in another case
    of the login (GitHub compares strings ignoring case, the script lowers them)."""
    wf = load("ai-review.yml")
    own = group(wf, ctx("pull_request_review", run_id=1, reviewer=MAINTAINER))
    for login in ("xomtra-admin", "XOMTRA-ADMIN", "Xomtra-Admin"):
        same = group(wf, ctx("pull_request_review", run_id=2, reviewer=login)) == own
        assert same == ai.is_owner({"login": login}), login


def test_pr_rules_does_not_depend_on_who_reviewed() -> None:
    """pr-rules keeps one group for all reviews: a review by another account may cancel
    the maintainer's run only because it runs the same check. Its script must not read
    the review: of the event only the PR and the repository, and no reviews endpoint."""
    tree = ast.parse((SCRIPTS / "pr_rules.py").read_text(encoding="utf-8"))
    texts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)]
    strings = [t.lower() for t in texts if isinstance(t, str)]
    for word in ("/reviews", "pull_request_review", "sender", "requested_reviewers"):
        assert not any(word in t for t in strings), word
    assert not any(re.search(r"\breview\b\W*\]?$", t) for t in strings)
    read = {
        k.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Subscript)
        and isinstance(n.value, ast.Name)
        and n.value.id == "event"
        and isinstance(k := n.slice, ast.Constant)
    }
    assert read == {"pull_request", "repository"}
    for n in ast.walk(tree):  # nothing reads the event in another way (get, items, a loop)
        if isinstance(n, ast.Name) and n.id == "event" and isinstance(n.ctx, ast.Load):
            parent = next(p for p in ast.walk(tree) if any(c is n for c in ast.iter_child_nodes(p)))
            assert isinstance(parent, ast.Subscript), ast.unparse(parent)
    wf = load("pr-rules.yml")
    steps = json.dumps(wf["jobs"])
    for context in ("github.event.review", "github.actor", "github.triggering_actor"):
        assert context not in steps
    assert "github.event.sender" not in steps


def test_the_evaluator_reads_the_expressions_as_github_does() -> None:
    """The evaluator itself, on cases with a known answer."""
    c = {"a": {"b": "X"}, "n": None}
    cases: list[tuple[str, Any]] = [
        ("a.b == 'x'", True),
        ("a.b != 'x'", False),
        ("a.b == 'x' && 'y' || 'z'", "y"),
        ("a.b == 'q' && 'y' || 'z'", "z"),
        ("n || ''", ""),
        ("format('-{0}', a.b)", "-X"),
        ("!(a.c)", True),
        ("'it''s'", "it's"),
    ]
    for text, want in cases:
        assert Expr(text, c).value() == want, text
