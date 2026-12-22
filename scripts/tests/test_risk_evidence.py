"""pr-rules: a release pull request carries the evidence of ADR 144 point 8."""

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("pr_rules", SCRIPTS / "pr_rules.py")
assert _spec
assert _spec.loader
rules = importlib.util.module_from_spec(_spec)
sys.modules["pr_rules"] = rules
_spec.loader.exec_module(rules)

REPO = "https://github.com/xomtra/xomtra"
SHA = "0123456789abcdef0123456789abcdef01234567"
FULL = f"Risk evidence: {SHA} · {REPO}/actions/runs/123 · {REPO}/pull/456"
NONE = "Risk evidence: no code of phases M3, M4, M5 or M7 since v0.16.0"


def errors(line: str, branch: str = "release-0.17.0") -> list[str]:
    found: list[str] = rules.risk_rules({"head": {"ref": branch}}, f"## Risk evidence\n\n{line}\n")
    return found


@pytest.mark.parametrize("line", [FULL, NONE, NONE + "-rc.1", NONE + "."])
def test_a_release_with_the_line_passes(line: str) -> None:
    assert errors(line) == []


@pytest.mark.parametrize(
    "line",
    [
        "",
        "Risk evidence:",
        "Risk evidence: not a release",
        "Risk evidence: none",
        f"<!-- {FULL} -->",
        NONE + "\n" + FULL,
        NONE.replace(" since v0.16.0", ""),
        NONE + ", except the new catalog",
        FULL.replace(SHA, SHA[:7]),
        FULL.replace("actions/runs/123", "actions"),
        FULL.replace("pull/456", "issues/456"),
        FULL.replace("xomtra/xomtra/pull", "someone/xomtra/pull"),
    ],
)
def test_a_release_without_the_evidence_fails(line: str) -> None:
    assert errors(line)


def test_only_a_release_needs_it() -> None:
    assert errors("", "claude/x") == []


def test_check_reports_it() -> None:
    template = (SCRIPTS.parent / ".github/pull_request_template.md").read_text(encoding="utf-8")
    pr = {"head": {"ref": "release-0.17.0"}, "labels": [{"name": "infra"}], "body": template}
    assert any("Risk evidence" in e for e in rules.check(pr, [])[0])
    pr["body"] = template.replace("Risk evidence: not a release", NONE)
    assert rules.check(pr, []) == ([], [])
