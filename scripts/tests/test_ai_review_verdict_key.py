"""A kept verdict needs the whole key (MOST 6.4, ADR 134 point 2E).

Every case runs ``main()`` twice: first the run of a push, whose log leaves the counts and
the key, then a review of the same head that reads that annotation back. In between one
thing changes that the verdict depends on, and the verdict must not be kept.
"""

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
HEAD, TIP, NEW_TIP, STALE = "c" * 40, "b" * 40, "a" * 40, "e" * 40
MAINTAINER, STRANGER = "xomtra-admin", "someone"
REF = "/repos/o/r/git/ref/heads/main"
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
        self.tip: Any = TIP
        self.pr: dict[str, Any] = {
            "number": 7,
            "title": "Title",
            "body": "Text",
            "labels": [{"name": "analyzy"}, {"name": "docs"}],
            "head": {"sha": HEAD},
            # GitHub keeps this at an older commit after a merge into main.
            "base": {"ref": "main", "sha": STALE},
        }
        self.diff = "+x\n"
        self.findings: list[dict[str, Any]] = []
        self.note: str | None = None
        self.conclusion = "success"
        self.model_calls = 0

    def __call__(  # noqa: PLR0911 - one answer per endpoint
        self, method: str, path: str, body: Any = None, accept: str | None = None
    ) -> Any:
        if accept and "diff" in accept:
            return self.diff
        if method in ("POST", "PATCH"):
            return None
        if path == REF:
            if isinstance(self.tip, Exception):
                raise self.tip
            return {"object": {"sha": self.tip}}
        if path == "/repos/o/r/pulls/7":
            return json.loads(json.dumps(self.pr))
        if path.startswith(f"/repos/o/r/commits/{HEAD}/check-runs?"):
            url = "https://github.com/o/r/actions/runs/1/job/1"
            app = {"slug": "github-actions"}
            run = {"id": 1, "status": "completed", "conclusion": self.conclusion, "app": app}
            return {"check_runs": [{**run, "details_url": url}]}
        if "/check-runs/1/annotations" in path:
            title = "xomtra-review-state"
            return [] if self.note is None else [{"title": title, "message": self.note}]
        if "/actions/runs/1/jobs" in path:
            return {"jobs": [{"id": 1, "name": "ai-review"}]}
        if path.endswith("/actions/runs/1"):
            pulls = [{"number": 7, "base": {"ref": "main"}}]
            return {"path": ".github/workflows/ai-review.yml", "pull_requests": pulls}
        return []

    def run(self, event: str, who: str = "") -> tuple[int, str]:
        ai = load(self.folder)

        def answer(_text: str) -> dict[str, Any]:
            self.model_calls += 1
            keys = ("to_verify", "definition_of_done", "security_checklist")
            result = {"summary": "s", "verdict": "comment", "findings": self.findings}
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
            "GITHUB_RUN_ID": "9",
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
    assert f"base={TIP}" in out  # what was compared is in the log (MOST 6.4)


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
    "a merge into main": (lambda w: setattr(w, "tip", NEW_TIP), "the tip of the base branch"),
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
    world.tip = NEW_TIP
    assert world.review()[0] == 0
    assert world.model_calls == 1


@pytest.mark.parametrize(
    "broken",
    [
        lambda note: note.split(" head=")[0],  # a run of the script before this key
        lambda note: note[:-1],
        lambda note: note + "0",
        lambda note: note.replace(" base=", " bass="),
        lambda note: re.sub(r" base=\S+", "", note),
        lambda note: note + " x",
    ],
)
def test_a_missing_or_malformed_key_never_matches(world: World, broken) -> None:
    world.push()
    world.note = broken(world.note)
    status, out = world.review()
    assert (status, world.model_calls) == (1, 1)
    assert "what it was given for is not known" in out


@pytest.mark.parametrize("tip", [OSError("down"), None, "main", ""])
def test_without_the_tip_of_the_base_the_review_runs_and_is_never_kept(
    world: World, tip: Any
) -> None:
    # At the push: the review runs as usual, but leaves no key.
    world.tip = tip
    world.push()
    assert world.note == "high=0 medium=0 low=0"
    status, _ = world.review()  # and an unknown tip on both sides is no match
    assert (status, world.model_calls) == (1, 1)


def test_the_tip_unreadable_only_at_the_review_is_no_match(world: World) -> None:
    world.push()
    world.tip = OSError("down")
    assert world.review()[0] == 1
    assert world.model_calls == 1


def test_a_missing_file_of_the_reviewer_leaves_no_key(world: World) -> None:
    (world.folder / "ai_review.py.lock").unlink()
    world.push()
    assert world.note == "high=0 medium=0 low=0"


def test_the_tip_is_read_before_the_diff(world: World) -> None:
    """A merge into main between the two makes the key too old, never too new."""
    real, world_calls = World.__call__, []

    class Watched(World):
        def __call__(self, method, path, body=None, accept=None):
            world_calls.append("diff" if accept and "diff" in accept else path)
            return real(self, method, path, body, accept)

    world.__class__ = Watched
    world.push()
    assert REF in world_calls
    assert world_calls.index(REF) < world_calls.index("diff")


def test_the_key_names_hashes_only(world: World) -> None:
    """The annotation is public: no text of the pull request or of a variable in it."""
    world.push()
    assert world.note
    key = world.note.removeprefix("high=0 medium=0 low=0 ")
    assert re.fullmatch(r"(?:[a-z]+=[0-9a-f]{40,64} ?){6}", key)
    assert f"diff={hashlib.sha256(json.dumps(world.diff).encode()).hexdigest()}" in key
