"""pr-rules: an approved ``security`` pull request carries the maintainer's checklist."""

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("pr_rules", SCRIPTS / "pr_rules.py")
assert _spec
assert _spec.loader
rules = importlib.util.module_from_spec(_spec)
sys.modules["pr_rules"] = rules
_spec.loader.exec_module(rules)

OWNER = rules.OWNERS[0]
HEAD, OLD = "a" * 40, "b" * 40
LINE = "Checklist confirmed"


def review(state: str, body: str | None = "", who: str = OWNER, sha: str = HEAD) -> dict[str, Any]:
    return {"state": state, "body": body, "user": {"login": who}, "commit_id": sha}


def errors(*reviews: dict[str, Any], label: str = "security") -> list[str]:
    pr = {"labels": [{"name": label}], "head": {"sha": HEAD}}
    found: list[str] = rules.checklist_rules(pr, list(reviews))
    return found


@pytest.mark.parametrize(
    "reviews",
    [
        [],
        [review("COMMENTED", "a question")],
        [review("APPROVED", who="passer-by")],
        [review("DISMISSED")],
        [review("APPROVED", sha=OLD)],
        [review("APPROVED", LINE)],
        [review("APPROVED", f"Looks good.\r\n\r\n{LINE.lower()}.\r\n")],
        [review("APPROVED"), review("COMMENTED", LINE)],
        [review("COMMENTED", LINE), review("APPROVED")],
    ],
)
def test_passes(reviews: list[dict[str, Any]]) -> None:
    assert errors(*reviews) == []


@pytest.mark.parametrize(
    "reviews",
    [
        [review("APPROVED")],
        [review("APPROVED", None)],
        [review("APPROVED", "Checklist not confirmed")],
        [review("APPROVED", f"{LINE}? Not yet.")],
        [review("APPROVED", f"<!-- {LINE} -->")],
        [review("APPROVED"), review("COMMENTED", LINE, who="xomtra-bot")],
        [review("APPROVED"), review("COMMENTED", LINE, sha=OLD)],
        [review("APPROVED"), review("DISMISSED", LINE)],
    ],
)
def test_an_approval_without_the_checklist_fails(reviews: list[dict[str, Any]]) -> None:
    assert errors(*reviews)


def test_only_security_needs_it() -> None:
    assert errors(review("APPROVED"), label="spike") == []


def test_the_job_reads_the_reviews(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    template = (SCRIPTS.parent / ".github/pull_request_template.md").read_text("utf-8")
    pr = {
        "number": 1,
        "labels": [{"name": "security"}],
        "body": template,
        "head": {"sha": HEAD, "ref": "claude/x"},
        "base": {"sha": OLD, "ref": "main"},
        "changed_files": 0,
    }
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": pr, "repository": {"full_name": "o/r"}}))
    given = [review("APPROVED", LINE)]
    monkeypatch.setattr(rules, "pr_files", lambda repo, number: [])
    monkeypatch.setattr(rules, "_get", lambda url: given if "/reviews?" in url else [])
    assert rules.main(str(event)) == 0
    given[0]["body"] = ""
    assert rules.main(str(event)) == 1


def test_an_approval_starts_the_job() -> None:
    text = (SCRIPTS.parent / ".github/workflows/pr-rules.yml").read_text("utf-8")
    assert "pull_request_review:\n    types: [submitted]" in text
    assert "pull-requests: read" in text
