"""A kept verdict needs the whole key (ADR 134 point 2E, ADR 143).

Every case runs ``main()`` twice: first the run of a push, whose log leaves the counts and
the key, then a review of the same head that reads that annotation back. In between one
thing changes that the verdict depends on, and the verdict must not be kept. A merge into
the base is no such thing (ADR 143): the model reads only the diff.
"""

import ast
import hashlib
import importlib.util
import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
FILES = ("ai_review.py", "ai_review.py.lock", "pr_rules.py", "xfail_rules.py")
HEAD = "c" * 40
SECURITY = [{"name": "security"}]
MAINTAINER, STRANGER = "xomtra-admin", "someone"
HIGH = {
    "severity": "high",
    "category": "bug",
    "finding_class": "integrity",
    "file": "app/x.py",
    "line": 1,
    "title": "t",
    "detail": "d",
}


def load(folder: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("key_ai_review", folder / "ai_review.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class World:
    """Pull request 7 into main, its one run of the review and the reviewer's own files."""

    def __init__(self, monkeypatch, capsys, tmp_path: Path) -> None:
        self.patch, self.capsys, self.tmp = monkeypatch, capsys, tmp_path
        self.folder = tmp_path / "scripts"
        self.folder.mkdir()
        for name in FILES:
            shutil.copy(SCRIPTS / name, self.folder / name)
        self.pr: dict[str, Any] = {
            "number": 7,
            "title": "Title",
            "body": "Text",
            "labels": [{"name": "analyzy"}, {"name": "docs"}],
            "head": {"sha": HEAD, "ref": "a&b", "label": "o:a&b"},
            "base": {"ref": "main", "sha": "b" * 40},
            "created_at": "2026-12-22T10:00:00Z",
        }
        self.diff = "+x\n"
        self.findings: list[dict[str, Any]] = []
        self.note: str | None = None
        self.conclusion = "success"
        self.model_calls = 0
        self.answers: list[Any] = []  # of the next reads; then self.findings
        self.prompts: list[str] = []
        self.files: list[dict[str, Any]] = []
        self.comments: list[dict[str, Any]] = []
        self.posted = ""
        self.events: list[dict[str, Any]] = []
        self.actions: dict[str, Any] = {}
        self.siblings: list[dict[str, Any]] = []
        self.old_note = ""  # of a run before run 1
        self.run_id = "9"
        self.url = "https://github.com/o/r/actions/runs/1/job/1"

    def __call__(  # noqa: PLR0911, PLR0912 - one answer per endpoint
        self, method: str, path: str, body: Any = None, accept: str | None = None
    ) -> Any:
        if accept and "diff" in accept:
            return self.diff
        if method in ("POST", "PATCH"):
            self.posted = body["body"]
            return None
        if "page=1" in path and "/pulls/7/files?" in path:
            return self.files
        if "page=1" in path and "/issues/7/comments?" in path:
            return self.comments
        if "page=1" in path and "/issues/7/events?" in path:
            label = {"event": "labeled", "id": 1, "label": {"name": "risk-ack"}}
            return [{**label, "actor": {"login": MAINTAINER}}, *self.events]
        if "page=1" in path and "/pulls/7/reviews?" in path:
            user = {"login": MAINTAINER}
            return [{"user": user, "commit_id": HEAD, "state": "APPROVED"}]
        if path == "/repos/o/r/pulls/7":
            return json.loads(json.dumps(self.pr))
        if path.startswith(f"/repos/o/r/commits/{HEAD}/check-runs?"):
            app = {"slug": "github-actions"}
            run = {"id": 1, "status": "completed", "conclusion": self.conclusion, "app": app}
            run["details_url"], run["started_at"] = self.url, "2026-12-22T10:05:00Z"
            old = {**run, "id": 2, "started_at": "2026-12-22T10:01:00Z"}
            return {"check_runs": [run, old] if self.old_note else [run]}
        if "/check-runs/2/annotations" in path:
            return [{"title": "xomtra-review-state", "message": self.old_note}]
        if "/check-runs/1/annotations" in path:
            title = "xomtra-review-state"
            return [] if self.note is None else [{"title": title, "message": self.note}]
        if "/actions/runs/1/jobs" in path:
            # Without filter=all only the jobs of the latest attempt, here a later one.
            jobs = [{"id": n, "name": "ai-review"} for n in (1, 2)] if "filter=all" in path else []
            return {"jobs": jobs}
        if path.endswith("/actions/runs/1"):
            pulls = [{"number": 7, "base": {"ref": "main"}}]
            return {
                "path": ".github/workflows/ai-review.yml",
                "pull_requests": pulls,
                "created_at": "2026-12-22T10:00:00Z",
                "head_branch": "a&b",
                **self.actions,
            }
        if path == "/repos/o/r/pulls?state=all&head=o%3Aa%26b&per_page=100&page=1":
            return self.siblings
        return []

    def run(self, event: str, who: str = "") -> tuple[int, str]:
        ai = load(self.folder)

        def answer(text: str) -> dict[str, Any]:
            self.model_calls += 1
            self.prompts.append(text)
            findings = self.answers.pop() if self.answers else self.findings
            if isinstance(findings, Exception):
                raise findings
            keys = ("to_verify", "definition_of_done", "security_checklist")
            result = {"summary": "s", "verdict": "comment", "findings": [dict(f) for f in findings]}
            return {**result, **{k: [] for k in keys}, "model": "fake", "tokens": (1, 1)}

        self.patch.setattr(ai, "github", self)
        self.patch.setattr(ai, "review", answer)
        payload = {
            "pull_request": {"number": 7, "head": {"sha": HEAD}},
            "review": {"user": {"login": who}},
        }
        where = self.tmp / "event.json"
        where.write_text(json.dumps(payload))
        for name, value in {
            "GITHUB_REPOSITORY": "o/r",
            "PR_NUMBER": "7",
            "ANTHROPIC_API_KEY": "k",
            "GITHUB_RUN_ID": self.run_id,
            "GITHUB_EVENT_NAME": event,
            "GITHUB_EVENT_PATH": str(where),
            "GITHUB_WORKFLOW_REF": "o/r/.github/workflows/ai-review.yml@refs/pull/7/merge",
        }.items():
            self.patch.setenv(name, value)
        status = ai.main()
        return status, self.capsys.readouterr().out

    def push(self) -> None:
        """The full review of a push; GitHub turns its notice into the annotation."""
        status, out = self.run("pull_request")
        found = re.search(r"^::notice title=xomtra-review-state::(.*)$", out, re.M)
        assert found
        self.note, self.conclusion = found.group(1), "failure" if status else "success"
        self.model_calls = 0
        # The model would now answer the opposite: a kept verdict differs from a new one.
        self.findings = [] if self.findings else [HIGH]

    def review(self, who: str = MAINTAINER) -> tuple[int, str]:
        return self.run("pull_request_review", who)


@pytest.fixture
def world(monkeypatch, capsys, tmp_path) -> World:
    for name in ("XOMTRA_REVIEW_OFF", "XOMTRA_REVIEW_MODEL", "XOMTRA_REVIEW_EFFORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return World(monkeypatch, capsys, tmp_path)


@pytest.mark.parametrize("who", [MAINTAINER, STRANGER])
@pytest.mark.parametrize("before", [[], [HIGH]])
def test_the_same_key_keeps_the_verdict(world: World, who: str, before: list[Any]) -> None:
    world.findings = before
    world.push()
    status, out = world.review(who)
    assert (status, world.model_calls) == (int(bool(before)), 0)
    assert "the verdict of run 1 stands" in out
    assert f"head={HEAD}" in out  # what was compared is in the log (MOST 6.4)


def test_a_merge_into_the_base_keeps_the_verdict(world: World) -> None:
    world.push()
    world.pr["base"]["sha"] = "a" * 40
    assert world.review()[0] == 0
    assert world.model_calls == 0


def other_pr(**kw: Any) -> dict[str, Any]:
    return {"number": 8, "state": "closed", "head": {"sha": HEAD}, "base": {"ref": "main"}, **kw}


BASES: dict[str, Callable[[World], Any]] = {
    "changed by hand": lambda w: w.events.append({"event": "base_ref_changed"}),
    "changed by GitHub": lambda w: w.events.append({"event": "automatic_base_change_succeeded"}),
    "a run older than the pull request": lambda w: w.actions.update(
        created_at="2026-12-22T09:59:59Z"
    ),
    "a run of another branch": lambda w: w.actions.update(head_branch="other"),
    "another pull request of the branch": lambda w: w.siblings.append(other_pr()),
}


@pytest.mark.parametrize("case", BASES)
@pytest.mark.parametrize("who", [MAINTAINER, STRANGER])
def test_a_verdict_perhaps_given_for_another_base_is_not_kept(
    world: World, case: str, who: str
) -> None:
    # N344-4: the workflow and the script of a run come from the base it was started for.
    world.push()
    BASES[case](world)
    assert world.review(who)[0] == 1
    assert world.model_calls == (who == MAINTAINER)


def test_a_run_of_this_pull_request_is_kept(world: World) -> None:
    world.push()
    world.siblings = [other_pr(number=7), other_pr(head={"sha": "d" * 40})]
    assert world.review()[0] == 0
    assert world.model_calls == 0


def test_the_order_of_the_labels_does_not_matter(world: World) -> None:
    world.push()
    world.pr["labels"].reverse()
    assert world.review()[0] == 0
    assert world.model_calls == 0


def edit(name: str) -> Callable[[World], None]:
    def change(world: World) -> None:
        with (world.folder / name).open("a") as fh:
            fh.write("\n# changed\n")

    return change


CHANGES: dict[str, tuple[Callable[[World], Any], str]] = {
    "the title": (lambda w: w.pr.update(title="Other"), "the title, description or labels"),
    "the description": (lambda w: w.pr.update(body="Other"), "the title, description or labels"),
    "the description removed": (lambda w: w.pr.update(body=None), "the title, description"),
    "text moved from the title": (
        lambda w: w.pr.update(title="Titl", body="eText"),
        "the title, description or labels",
    ),
    "a label": (lambda w: w.pr["labels"].pop(), "the title, description or labels"),
    "the model": (
        lambda w: w.patch.setenv("XOMTRA_REVIEW_MODEL", "claude-haiku-9"),
        "the model or its effort",
    ),
    "the effort": (
        lambda w: w.patch.setenv("XOMTRA_REVIEW_EFFORT", "low"),
        "the model or its effort",
    ),
    "the script": (edit("ai_review.py"), "the script of the review"),
    "the lock file": (edit("ai_review.py.lock"), "the script of the review"),
    "the PR rules it loads": (edit("pr_rules.py"), "the script of the review"),
    "the diff": (lambda w: setattr(w, "diff", "+y\n"), "the diff"),
}


@pytest.mark.parametrize("name", CHANGES)
def test_a_changed_part_is_reviewed_again_after_the_maintainers_review(
    world: World, name: str
) -> None:
    change, words = CHANGES[name]
    world.push()
    change(world)
    status, out = world.review()
    assert (status, world.model_calls) == (1, 1)
    assert "stands" not in out
    assert f"changed since its verdict: {words}" in out


@pytest.mark.parametrize("name", CHANGES)
def test_a_changed_part_fails_a_strangers_review_without_the_model(world: World, name: str) -> None:
    world.push()
    CHANGES[name][0](world)
    status, out = world.review(STRANGER)
    assert (status, world.model_calls) == (1, 0)
    assert "stands" not in out
    assert "re-run the job" in out


def test_a_red_verdict_is_reviewed_again_too(world: World) -> None:
    world.findings = [HIGH]
    world.push()
    world.pr["body"] = "Other"
    assert world.review()[0] == 0
    assert world.model_calls == 1


@pytest.mark.parametrize(
    "broken",
    [
        lambda note: note.split(" head=")[0],  # a run of the script before this key
        lambda note: note[:-1],
        lambda note: note + "0",
        lambda note: note.replace(" model=", " modem="),
        lambda note: re.sub(r" model=\S+", "", note),
        lambda note: note + " x",
    ],
)
def test_a_missing_or_malformed_key_never_matches(world: World, broken) -> None:
    world.push()
    world.note = broken(world.note)
    status, out = world.review()
    assert (status, world.model_calls) == (1, 1)
    assert "what it was given for is not known" in out


def test_a_missing_file_of_the_reviewer_leaves_no_key(world: World) -> None:
    (world.folder / "ai_review.py.lock").unlink()
    world.push()
    assert world.note == "high=0 medium=0 low=0"


class Overloaded(Exception):  # noqa: N818 - the shape of an API error of the SDK
    status_code = 529


# --- two readers of a strict pull request (ADR 143) ---------------------------------------


@pytest.mark.parametrize(
    ("labels", "files", "reads"),
    [
        ([], [{"filename": "app/x.py"}], 1),
        (SECURITY, [], 2),
        ([], [{"filename": "scripts/x.py"}], 2),
        ([], [{"filename": "deploy/caddy/Caddyfile"}], 2),
        ([], [{"filename": ".github/workflows/x.yml"}], 2),
    ],
)
def test_a_strict_pr_has_two_readers(world: World, labels, files, reads: int) -> None:
    world.pr["labels"], world.files = labels, files
    assert world.run("pull_request")[0] == 0
    assert world.model_calls == reads
    assert len(set(world.prompts)) == reads  # each has its own fence


@pytest.mark.parametrize("answers", [[[HIGH], []], [[], [HIGH]]])
def test_a_high_finding_of_either_reader_fails(world: World, answers: list[Any]) -> None:
    world.pr["labels"], world.answers = SECURITY, answers
    status, out = world.run("pull_request")
    assert status == 1
    assert "::high=1 medium=0 low=0 head=" in out


@pytest.mark.parametrize("answers", [[Overloaded("x"), []], [[], Overloaded("x")]])
def test_one_reader_is_no_review_of_a_strict_pr(world: World, answers: list[Any]) -> None:
    world.pr["labels"], world.answers = SECURITY, answers
    status, out = world.run("pull_request")
    assert status == 1
    assert "xomtra-review-state" not in out


def test_the_limit_of_two_readers_is_known(world: World) -> None:
    """The accepted limit (ADR 143): what both readers miss, the approval does not find."""
    world.pr["labels"] = SECURITY
    world.push()  # afterwards the model would report a finding of high severity
    assert world.findings == [HIGH]
    status, out = world.review()
    assert (status, world.model_calls) == (0, 0)
    assert "the verdict of run 1 stands" in out


def test_every_place_that_decides_on_a_kept_verdict_is_listed() -> None:
    """A new place that keeps a verdict or asks whether a pull request is strict fails here
    until it has its tests (MOST kap. 8, ADR 143)."""
    watched = {"strict", "is_strict", "changes_github", "foreign_base", "full_run", "reviews"}
    tree = ast.parse((SCRIPTS / "ai_review.py").read_text())
    places = {
        (node.id, function.name)
        for function in tree.body
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Name) and node.id in {*watched, "STRICT_READS"}
    }
    assert places == {
        ("strict", "failed"),  # an outage fails a strict one
        ("strict", "is_strict"),
        ("is_strict", "acknowledge"),  # also needs the maintainer's approval
        ("is_strict", "review_off"),  # the switch has no effect
        ("is_strict", "review_skip"),  # approval and 24 hours
        ("is_strict", "main"),  # two readers
        ("STRICT_READS", "main"),
        ("reviews", "main"),
        ("changes_github", "own_review"),  # no verdict is kept
        ("changes_github", "foreign_review"),
        ("full_run", "own_review"),
        ("full_run", "foreign_review"),
        ("foreign_base", "full_run"),
        ("foreign_base", "known_high"),
    }


def test_the_approval_of_a_strict_pr_calls_no_reader(world: World) -> None:
    world.pr["labels"] = SECURITY
    world.push()
    assert world.review()[0] == 0
    assert world.model_calls == 0


@pytest.mark.parametrize(
    ("answers", "lines", "status"),
    [
        ([[HIGH], [HIGH]], 1, 0),  # the same finding of both readers
        ([[HIGH, HIGH], [HIGH]], 1, 1),  # a second one of one reader stays blocking
        ([[HIGH, HIGH], [HIGH]], 2, 0),
        ([[HIGH], [{**HIGH, "line": 90}]], 1, 1),  # another line, another finding (N344-3)
        ([[HIGH], [{**HIGH, "title": "u"}]], 1, 1),  # as is another title
        ([[HIGH], [{**HIGH, "title": "u"}]], 2, 0),
    ],
)
def test_one_line_acknowledges_one_finding(
    world: World, answers: list[Any], lines: int, status: int
) -> None:
    world.pr["labels"] = [*SECURITY, {"name": "risk-ack"}]
    line = f"/risk-ack {HEAD} app/x.py integrity ADR-143"
    at = "2026-12-22T10:00:00Z"
    comment = {"user": {"login": MAINTAINER}, "created_at": at, "updated_at": at}
    world.comments = [{**comment, "body": "\n".join([line] * lines)}]
    world.answers = answers
    assert world.run("pull_request")[0] == status


def test_the_comment_prints_one_line_per_finding(world: World) -> None:
    other = {**HIGH, "title": "u"}
    world.pr["labels"], world.answers = SECURITY, [[HIGH, HIGH], [HIGH, other]]
    world.run("pull_request")
    assert world.posted.count("/risk-ack ") == 3  # one shared by both readers
    assert "Findings of 2 independent reads" in world.posted


def test_the_cost_is_the_sum_of_the_reads() -> None:
    ai = load(SCRIPTS)
    model = {"model": "claude-haiku-5-5"}
    # Together above the limit for long prompts, each of them below it.
    text = ai.cost({**model, "reads": [(60_000, 1000), (60_000, 1000)]})
    assert "120,000 input and 2,000 output" in text
    assert "$0.013" in text


# --- an outage after a high finding (N344-1) ----------------------------------------------


@pytest.mark.parametrize("name", CHANGES)
def test_an_outage_never_turns_a_high_finding_green(world: World, name: str) -> None:
    world.findings = [HIGH]
    world.push()
    CHANGES[name][0](world)
    world.answers = [Overloaded("x")]
    status, out = world.review()
    assert (status, world.model_calls) == (1, 1)
    assert "its last review found a finding of high severity" in out


def test_an_outage_after_a_review_without_a_high_finding_passes(world: World) -> None:
    world.push()
    world.pr["body"] = "Other"
    world.answers = [Overloaded("x")]
    assert world.review()[0] == 0


def test_an_outage_at_a_repeated_run_knows_its_first_attempt(world: World) -> None:
    world.findings = [HIGH]
    world.push()
    world.run_id = "1"  # a re-run keeps the id of its run (N344-2)
    world.answers = [Overloaded("x")]
    assert world.run("pull_request")[0] == 1


@pytest.mark.parametrize("case", BASES)
def test_a_green_run_of_another_base_hides_no_high_finding(world: World, case: str) -> None:
    world.push()
    world.old_note = "high=1 medium=0 low=0"
    BASES[case](world)  # N344-6
    world.answers = [Overloaded("x")]
    assert world.review()[0] == 1


NOT_THIS_PR: dict[str, Callable[[World], Any]] = {
    "no run of Actions": lambda w: setattr(w, "url", "https://github.com/o/r/runs/1"),
    "a run into another base": lambda w: w.actions.update(
        pull_requests=[{"number": 7, "base": {"ref": "side"}}]
    ),
}


@pytest.mark.parametrize("case", NOT_THIS_PR)
def test_a_high_finding_elsewhere_does_not_block_in_an_outage(world: World, case: str) -> None:
    world.findings = [HIGH]
    world.push()
    NOT_THIS_PR[case](world)
    world.answers = [Overloaded("x")]
    assert world.run("pull_request")[0] == 0


def test_the_key_names_hashes_only(world: World) -> None:
    """The annotation is public: no text of the pull request or of a variable in it."""
    world.push()
    assert world.note
    key = world.note.removeprefix("high=0 medium=0 low=0 ")
    assert re.fullmatch(r"(?:[a-z]+=[0-9a-f]{40,64} ?){5}", key)
    assert f"diff={hashlib.sha256(json.dumps(world.diff).encode()).hexdigest()}" in key
