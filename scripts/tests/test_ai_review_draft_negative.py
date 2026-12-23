"""Independent negative tests: the check ``ai-review`` of a draft (PR #402, ADR 103).

Written by a session other than the author of PR #402 (MOST 2.2.1, 14.1 and 17.11). The
requirement: the check is never skipped, and it is green only after the model reviewed the
commit without a high finding, whatever the order of labels, reviews, pushes and changes
between draft and ready.

The whole job runs here as the workflow has it: its conditions are evaluated, its shell
steps run in bash with a fake ``gh``, and its last step is ``main()`` in the simulation of
GitHub from test_ai_review_key_paths_negative.py. A condition or a step this file does not
know is an error, so a change of the job needs a look here. The seeded faults at the end
show that the rules below notice a broken job.
"""

import copy
import importlib.util
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / ".github/workflows/ai-review.yml").read_text()
_spec = importlib.util.spec_from_file_location(
    "draft_key_paths", Path(__file__).with_name("test_ai_review_key_paths_negative.py")
)
assert _spec
assert _spec.loader
base: Any = importlib.util.module_from_spec(_spec)
sys.modules["draft_key_paths"] = base
_spec.loader.exec_module(base)
gh = base.gh

HAIKU = re.compile(r"claude-haiku-[0-9-]+")
REVIEW = "uv run --locked --script base/scripts/ai_review.py"
# Answers only the one question, as `gh api` does; anything else is a 404.
FAKE_GH = """#!/bin/bash
if [ "$*" = "api repos/o/r/pulls/7 --jq .draft" ]; then printf '%b' "$ANSWER"; exit "$STATUS"; fi
echo '{"message":"Not Found","status":"404"}'; echo "gh: Not Found (HTTP 404)" >&2; exit 1
"""


class Job:
    """The job ``ai-review`` of a workflow text on pull request 7 of the simulation."""

    def __init__(self, sim: Any, workflow: str = SOURCE) -> None:
        self.sim = sim
        self.job: dict[str, Any] = yaml.safe_load(workflow)["jobs"]["ai-review"]
        self.draft = True
        self.answer: tuple[str, int] | None = None  # what `gh` prints and its exit status
        self.head_repo: str | None = base.REPO
        self.model = ""  # the repository variable
        self.events: dict[int, dict[str, Any]] = {}
        self.reviewed: set[str] = set()  # heads the model reviewed without a high finding
        self.broken_rules: list[str] = []
        self.shells: dict[Any, tuple[int, str]] = {}
        self.bin = sim.tmp / "bin"
        self.bin.mkdir(exist_ok=True)
        (self.bin / "gh").write_text(FAKE_GH)
        (self.bin / "gh").chmod(0o755)

    # --- the expressions of the workflow

    def value(self, text: str, event: dict[str, Any]) -> Any:
        text = text.strip()
        if found := re.fullmatch(r"'([^']*)'", text):
            return found.group(1)
        if text == "hashFiles('base/scripts/ai_review.py')":
            return "a hash"
        known = {
            "true": True,
            "false": False,
            "github.repository": base.REPO,
            "github.token": "token",
            "github.event_name": event["name"],
            "github.event.pull_request.number": base.NUMBER,
            "github.event.pull_request.draft": event["draft"],
            "github.event.pull_request.head.repo.full_name": self.head_repo,
            "github.event.review.user.login": event["who"],
            "secrets.ANTHROPIC_API_KEY": "not-a-key",
            "vars.XOMTRA_REVIEW_MODEL": self.model,
            "vars.XOMTRA_REVIEW_EFFORT": "",
            "vars.XOMTRA_REVIEW_OFF": "",
        }
        return known[text]  # an unknown one is an error of this file

    def true(self, condition: str, event: dict[str, Any], *, ok: bool) -> bool:
        condition = condition.strip().removeprefix("${{").removesuffix("}}").strip()
        states = {"always()": True, "success()": ok, "failure()": not ok, "!cancelled()": True}
        # Without a function of the state, GitHub adds `success() &&`.
        if not any(name in condition for name in states):
            condition = f"success() && {condition}" if condition else "success()"
        return any(
            all(self.term(t.strip(), event, states) for t in part.split("&&"))
            for part in condition.split("||")
        )

    def term(self, term: str, event: dict[str, Any], states: dict[str, bool]) -> bool:
        if term in states:
            return states[term]
        for sign in ("==", "!="):
            if sign in term:
                left, right = (self.value(t, event) for t in term.split(sign))
                return bool((left == right) == (sign == "=="))
        return bool(self.value(term, event))

    def env(self, step: dict[str, Any], event: dict[str, Any]) -> dict[str, str]:
        def fill(found: re.Match[str]) -> str:
            value = self.value(found.group(1), event)
            return str(value).lower() if isinstance(value, bool) else str(value)

        return {
            name: re.sub(r"\$\{\{(.*?)\}\}", fill, str(text))
            for name, text in (step.get("env") or {}).items()
        }

    # --- one run

    def shell(self, script: str, env: dict[str, str]) -> tuple[int, str]:
        text, status = self.answer or (("true\n" if self.draft else "false\n"), 0)
        key = (script, tuple(env.items()), text, status)
        if key not in self.shells:
            done = subprocess.run(  # noqa: S603
                ["bash", "-e", "-c", script],  # noqa: S607
                env={
                    **env,
                    "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "ANSWER": text,
                    "STATUS": str(status),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.shells[key] = (done.returncode, done.stdout)
        return self.shells[key]

    def run(self, name: str, who: str = "", cancelled: bool = False, again: int = 0) -> str:
        """The conclusion of the check for a new event, or for run ``again`` once more: a
        repeated run keeps the event of the first time."""
        sim, sent = self.sim, len(self.sim.requests)
        event = self.events[again] if again else {"name": name, "who": who, "draft": self.draft}
        run_id = again or sim.runs + 1
        self.events[run_id] = event
        ok, out, recorded = self.true(self.job.get("if", ""), event, ok=True), "", False
        skipped = not ok
        for step in [] if skipped else self.job["steps"]:
            if not self.true(step.get("if", ""), event, ok=ok):
                continue
            status = 0
            if step.get("run", "").strip() == REVIEW:
                sim.patch.setenv(
                    "XOMTRA_REVIEW_MODEL", self.env(step, event)["XOMTRA_REVIEW_MODEL"]
                )
                run = sim.run(event["name"], event["who"], again=again)
                assert run.crash is None
                status, recorded = run.status, True
            elif "run" in step:
                status, text = self.shell(step["run"], self.env(step, event))
                out += text
            else:
                assert re.match(r"(actions/checkout|astral-sh/setup-uv)@", step["uses"])
            ok = ok and (status == 0 or bool(step.get("continue-on-error")))
        conclusion = "skipped" if skipped else "success" if ok else "failure"
        if cancelled:
            conclusion = "cancelled"
        if recorded:
            sim.checks[-1]["conclusion"] = conclusion
        else:
            sim.runs = max(sim.runs, run_id)
            sim.record(run_id, conclusion, out)
        self.judge(conclusion, sim.requests[sent:])
        return conclusion

    def judge(self, conclusion: str, requests: list[dict[str, Any]]) -> None:
        if requests and not self.sim.answer:
            self.reviewed.add(base.HEAD)
        rules = {
            "skipped": conclusion == "skipped",
            "green for a draft": conclusion == "success" and self.draft,
            "green without a review": conclusion == "success" and base.HEAD not in self.reviewed,
            "a draft was sent to the model": bool(requests) and self.draft,
            "another model": any(not HAIKU.fullmatch(r["model"]) for r in requests),
        }
        self.broken_rules += [name for name, broken in rules.items() if broken]

    # --- what people do

    def do(self, action: str) -> str | None:
        """The conclusion of the run the action starts, None when it starts none."""
        pull = "pull_request"
        if action == "to draft":  # starts no run
            self.draft = True
            return None
        if action == "ready":
            self.draft = False
        elif action == "push":
            base.HEAD = f"{int(base.HEAD, 16) + 1:040x}"
            self.sim.checks = []
            self.events = {}
        elif action == "label":
            labels = self.sim.labels
            labels.remove("docs") if "docs" in labels else labels.append("docs")
        elif action == "approve":
            return self.run(f"{pull}_review", base.OWNER)
        elif action == "stranger":
            return self.run(f"{pull}_review", base.STRANGER)
        elif action == "again":
            return self.run("", again=max(self.events)) if self.events else None
        elif action == "cancelled":
            return self.run(pull, cancelled=True)
        return self.run(pull)

    STATE = ("checks", "notes", "labels", "runs", "requests")

    def save(self) -> Any:
        mine = (self.draft, dict(self.events), set(self.reviewed), base.HEAD)
        return copy.deepcopy({k: getattr(self.sim, k) for k in self.STATE}), mine

    def restore(self, saved: Any) -> None:
        sim, (self.draft, events, reviewed, base.HEAD) = saved
        self.events, self.reviewed = dict(events), set(reviewed)
        for name, value in copy.deepcopy(sim).items():
            setattr(self.sim, name, value)

    def explore(self, depth: int, path: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
        """Every order of ``depth`` actions; yields those that break a rule."""
        saved = self.save()
        for action in ACTIONS if depth else ():
            if (action == "ready" and not self.draft) or (action == "to draft" and self.draft):
                continue
            self.broken_rules = []
            self.do(action)
            if self.broken_rules:
                yield (*path, action, *self.broken_rules)
            yield from self.explore(depth - 1, (*path, action))
            self.restore(saved)


ACTIONS = ("ready", "to draft", "label", "approve", "stranger", "push", "again", "cancelled")


@pytest.fixture
def job(gh: Any, monkeypatch: pytest.MonkeyPatch) -> Job:
    monkeypatch.setattr(base, "HEAD", base.HEAD)  # `push` changes it
    return Job(gh)


# --- 0. the allowed case works, else the refusals below prove nothing --------------------


def test_ready_is_reviewed_and_the_approval_keeps_the_verdict(job: Job) -> None:
    assert job.do("label") == "failure"
    assert job.do("ready") == "success"
    assert job.do("approve") == "success"
    assert len(job.sim.requests) == 1


def test_an_approval_of_the_draft_is_no_dead_end(job: Job) -> None:
    """The red run of the approval passes when it is repeated after the review."""
    assert job.do("approve") == "failure"
    approval = max(job.events)
    assert job.do("ready") == "success"
    assert job.run("", again=approval) == "success"
    assert not job.broken_rules


# --- 1. the order of the events ------------------------------------------------------------


@pytest.mark.parametrize("draft", [True, False])
@pytest.mark.parametrize("labels", [["docs", "infra"], ["docs", "security"]])
def test_no_order_of_events_gives_green_without_a_review(
    job: Job, draft: bool, labels: list[str]
) -> None:
    job.draft, job.sim.labels = draft, labels
    assert list(job.explore(3)) == []


@pytest.mark.parametrize("draft", [True, False])
def test_no_order_of_events_hides_a_high_finding(job: Job, draft: bool) -> None:
    job.draft, job.sim.answer = draft, [base.HIGH]
    assert list(job.explore(3)) == []


@pytest.mark.parametrize(
    "path",
    [
        "label approve ready cancelled approve",
        "approve ready to_draft approve ready again",
        "ready to_draft push approve again ready stranger",
        "stranger label ready cancelled stranger again",
        "ready approve to_draft again label ready approve",
        "label label label ready cancelled cancelled approve again",
    ],
)
@pytest.mark.parametrize("high", [True, False])
def test_longer_orders(job: Job, path: str, high: bool) -> None:
    job.sim.answer = [base.HIGH] if high else []
    ends = [job.do(action.replace("_", " ")) for action in path.split()]
    assert not job.broken_rules
    if high:
        assert "success" not in ends


def test_a_repeated_green_run_fails_once_it_is_a_draft_again(job: Job) -> None:
    assert job.do("ready") == "success"
    job.do("to draft")
    assert job.do("again") == "failure"
    assert len(job.sim.requests) == 1


# --- 2. the answer of the API --------------------------------------------------------------

UNCLEAR = {
    "nothing": ("", 0),
    "an empty line": ("\n", 0),
    "null": ("null\n", 0),
    "a string": ('"false"\n', 0),
    "capitals": ("FALSE\n", 0),
    "a space after it": ("false \n", 0),
    "a space before it": (" false\n", 0),
    "a carriage return": ("false\\r\n", 0),
    "cut off": ("fals", 0),
    "twice": ("false\nfalse\n", 0),
    "a zero": ("0\n", 0),
    "an object": ('{"draft":false}\n', 0),
    "a page of a proxy": ("<html>false</html>\n", 0),
    "an error with a body": ('{"message":"Bad credentials","status":"401"}\n', 1),
    "right, then an error": ("false\n", 1),
    "right, then killed": ("false\n", 137),
    "signed out": ("", 4),
}


@pytest.mark.parametrize("event", ["pull_request", "pull_request_review"])
@pytest.mark.parametrize("case", UNCLEAR)
def test_an_unclear_answer_is_never_a_ready_pull_request(job: Job, case: str, event: str) -> None:
    job.draft, job.answer = False, UNCLEAR[case]
    assert job.run(event, base.OWNER) == "failure"
    assert not job.sim.requests


def test_without_gh_the_check_fails(job: Job) -> None:
    job.draft = False
    (job.bin / "gh").write_text("#!/nonexistent\n")
    assert job.run("pull_request") == "failure"
    assert not job.sim.requests


# --- 3. forks and the model ----------------------------------------------------------------


@pytest.mark.parametrize("draft", [True, False])
@pytest.mark.parametrize("fork", ["someone/r", None])  # None: the fork was deleted
def test_a_fork_is_never_green(job: Job, fork: str | None, draft: bool) -> None:
    job.head_repo, job.draft = fork, draft
    for action in ("label", "approve", "stranger", "again"):
        assert job.do(action) == "failure"
    assert not job.sim.requests


@pytest.mark.parametrize("model", ["claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5 x"])
def test_another_model_never_reviews(job: Job, model: str) -> None:
    job.model, job.draft = model, False
    for action in ("label", "approve", "stranger", "again"):
        assert job.do(action) == "failure"
    assert not job.sim.requests


def test_only_the_repository_variable_names_the_model() -> None:
    lines = [line.strip() for line in SOURCE.splitlines() if "MODEL" in line]
    assert lines == ["XOMTRA_REVIEW_MODEL: ${{ vars.XOMTRA_REVIEW_MODEL }}"]
    assert "claude-" not in SOURCE


# --- 4. the job around the steps -------------------------------------------------------------


def test_nothing_around_the_steps_makes_the_check_pass() -> None:
    job = yaml.safe_load(SOURCE)["jobs"]["ai-review"]
    assert not {"if", "needs", "strategy", "continue-on-error", "uses", "defaults"} & set(job)
    assert job["name"] == "ai-review"
    assert not [s for s in job["steps"] if "continue-on-error" in s or "shell" in s]


def test_no_other_job_has_the_name_of_the_check() -> None:
    """GitHub knows the required check by its name and app only."""
    named = [
        (path.name, key)
        for path in sorted((ROOT / ".github/workflows").glob("*.y*ml"))
        for key, job in yaml.safe_load(path.read_text())["jobs"].items()
        if "ai-review" in (key, job.get("name"))
    ]
    assert named == [("ai-review.yml", "ai-review")]


# --- 5. seeded faults --------------------------------------------------------------------------

DRAFT_IF = "github.event.pull_request.draft == false"
READ = 'draft="$(gh api "$PR_URL" --jq .draft)" || draft=unknown'
STEP = "      - name: A draft is not reviewed\n"
FAULTS = {
    "the job is skipped for a draft": (
        "    runs-on: ubuntu",
        f"    if: {DRAFT_IF}\n    runs-on: ubuntu",
    ),
    "the job is skipped for a review of a draft": (
        "    runs-on: ubuntu",
        f"    if: github.event_name == 'pull_request' || {DRAFT_IF}\n    runs-on: ubuntu",
    ),
    "the job is skipped for another account": (
        "    runs-on: ubuntu",
        "    if: github.event.review.user.login != 'passer-by'\n    runs-on: ubuntu",
    ),
    "the state is that of the event": (READ, 'draft="${DRAFT}"'),
    "a draft passes": (
        're-run this job."\n            exit 1',
        're-run this job."\n            exit 0',
    ),
    "the step may fail": (STEP, f"{STEP}        continue-on-error: true\n"),
    "the step runs for a push only": (
        STEP,
        f"{STEP}        if: github.event_name == 'pull_request'\n",
    ),
    "the review runs after a failed step": (
        "      - name: Independent review\n",
        "      - name: Independent review\n        if: always()\n",
    ),
}


@pytest.mark.parametrize("fault", FAULTS)
def test_the_orders_notice_a_seeded_fault(job: Job, fault: str) -> None:
    old, new = FAULTS[fault]
    assert SOURCE.count(old) == 1, "update this fault to the current workflow"
    text = SOURCE.replace(old, new)
    if "${DRAFT}" in new:
        text = text.replace(
            "          PR_URL: repos",
            "          DRAFT: ${{ github.event.pull_request.draft }}\n          PR_URL: repos",
        )
    assert list(Job(job.sim, text).explore(3))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("draft=unknown", "draft=false"),
        ('"$draft" != false', '"$draft" = true'),
        (" || draft=unknown", " || true"),
    ],
)
def test_the_answers_notice_a_seeded_fault(job: Job, old: str, new: str) -> None:
    assert SOURCE.count(old) == 1, "update this fault to the current workflow"
    bad = Job(job.sim, SOURCE.replace(old, new))
    bad.draft = False
    ends = []
    for bad.answer in UNCLEAR.values():
        ends.append(bad.run("pull_request"))
    assert "success" in ends
