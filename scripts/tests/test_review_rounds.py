"""pr-rules: the review rounds and the size exception of the PR template (ADR 121)."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

SCRIPTS = Path(__file__).resolve().parent.parent
TEMPLATE = SCRIPTS.parent / ".github" / "pull_request_template.md"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rules = load("pr_rules")

BASE = "## Summary\n\nx\n\n## Definition of done\n\n- [x] Tests\n\n## Security impact\n\nNo.\n"


def pr(body: str) -> dict[str, Any]:
    return {"labels": [{"name": "infra"}], "body": body}


def code(lines: int) -> list[dict[str, Any]]:
    return [{"filename": "scripts/tool.py", "additions": lines, "deletions": 0}]


def test_the_template_itself_passes() -> None:
    body = TEMPLATE.read_text(encoding="utf-8")
    assert rules.check(pr(body), code(50)) == ([], [])


def test_the_template_over_the_goal_needs_its_section_filled() -> None:
    body = TEMPLATE.read_text(encoding="utf-8")
    errors, _ = rules.check(pr(body), code(401))
    assert any("Size exception" in e for e in errors)
    filled = body.replace("## Size exception\n\nNone.", "## Size exception\n\nOne loader.")
    assert filled != body
    errors, warnings = rules.check(pr(filled), code(401))
    assert errors == []
    assert any("size exception given (One loader." in w for w in warnings)


def test_a_description_with_crlf_line_ends() -> None:
    # Descriptions edited on github.com end their lines with CRLF; the patterns allow it.
    body = (BASE + "\nReview rounds: 1\n\n## Size exception\n\nOne loader.\n").replace("\n", "\r\n")
    errors, warnings = rules.check(pr(body), code(401))
    assert errors == []
    assert any("(One loader.)" in w for w in warnings)


def test_the_rounds_line_is_required() -> None:
    errors, _ = rules.check(pr(BASE), [])
    assert any("Review rounds" in e for e in errors)
    assert rules.check(pr(BASE + "\nReview rounds: 2\n"), code(150)) == ([], [])
    # Any case, a trailing full stop, but a number.
    assert rules.check(pr(BASE + "\nreview rounds: 1.\n"), []) == ([], [])
    errors, _ = rules.check(pr(BASE + "\nReview rounds: n\n"), [])
    assert any("Review rounds" in e for e in errors)


def test_a_rounds_line_inside_a_comment_does_not_count() -> None:
    errors, _ = rules.check(pr(BASE + "\n<!--\nReview rounds: 0\n-->\n"), [])
    assert any("Review rounds" in e for e in errors)


def test_rounds_over_the_budget_warn() -> None:
    _, warnings = rules.check(pr(BASE + "\nReview rounds: 3\n"), code(99))
    assert any("budget of 2" in w for w in warnings)
    assert rules.check(pr(BASE + "\nReview rounds: 3\n"), code(100)) == ([], [])
    _, warnings = rules.check(pr(BASE + "\nReview rounds: 4\n"), code(100))
    assert any("budget of 3" in w for w in warnings)


def test_over_the_size_goal_needs_a_reason() -> None:
    body = BASE + "\nReview rounds: 0\n"
    errors, _ = rules.check(pr(body), code(401))
    assert any("Size exception" in e for e in errors)
    for empty in ("None.", "none", "n/a", "-", "<!-- why -->", ""):
        section = f"\n## Size exception\n\n{empty}\n\n## Tests\n\nx\n"
        errors, _ = rules.check(pr(body + section), code(401))
        assert any("Size exception" in e for e in errors), empty
    reason = "\n## Size exception\n\nOne migration and its loader; split halves would not run.\n"
    errors, warnings = rules.check(pr(body + reason + "\n## Tests\n\nran\n"), code(401))
    assert errors == []
    assert any("size exception given (One migration" in w for w in warnings)


def test_the_reason_ends_at_the_next_heading() -> None:
    body = BASE + "\nReview rounds: 0\n\n## Size exception\n\nNone.\n\n## Tests\n\nAll of them.\n"
    errors, _ = rules.check(pr(body), code(401))
    assert any("Size exception" in e for e in errors)


def test_within_the_goal_no_reason_is_needed() -> None:
    assert rules.check(pr(BASE + "\nReview rounds: 0\n"), code(400)) == ([], [])


def test_a_release_pr_needs_the_rounds_line_too() -> None:
    # The release PR is written by hand (docs/releasing.md); ai-review runs on it too.
    base = BASE + "\nRisk evidence: no code of phases M3, M4, M5 or M7 since v0.13.1\n"
    release = {**pr(base), "head": {"ref": "release-0.14.0"}}
    changelog = [{"filename": "CHANGELOG.md", "additions": 900, "deletions": 0}]
    errors, _ = rules.check(release, changelog)
    assert errors == [
        "The description lacks the line 'Review rounds: <n>' of the PR template "
        "(ADR 121): a number after it, at the start of a line, outside a comment."
    ]
    release["body"] = base + "\nReview rounds: 1\n"
    assert rules.check(release, changelog) == ([], [])


def test_only_added_and_changed_lines_count() -> None:
    # PRCAT 6.1: a refactor removing 350 lines and adding 100 is 100 lines.
    refactor = [{"filename": "scripts/tool.py", "additions": 100, "deletions": 350}]
    assert rules.check(pr(BASE + "\nReview rounds: 0\n"), refactor) == ([], [])
    over = [{"filename": "scripts/tool.py", "additions": 401, "deletions": 0}]
    errors, _ = rules.check(pr(BASE + "\nReview rounds: 0\n"), over)
    assert any("401 added and changed lines" in e for e in errors)


def test_the_rounds_line_may_carry_a_note() -> None:
    body = BASE + "\nReview rounds: 2 (one high finding fixed)\n"
    assert rules.check(pr(body), code(150)) == ([], [])
    errors, _ = rules.check(pr(BASE + "\nReview rounds: 12x\n"), [])
    assert any("Review rounds" in e for e in errors)


def test_a_size_section_inside_a_comment_does_not_count() -> None:
    body = BASE + "\nReview rounds: 0\n<!--\n## Size exception\n\nIt is big.\n-->\n"
    errors, _ = rules.check(pr(body), code(401))
    assert any("Size exception" in e for e in errors)


def test_renovate_is_exempt_from_the_rounds_rule() -> None:
    renovate = {**pr(""), "labels": [{"name": "dependencies"}], "user": {"login": "renovate[bot]"}}
    assert rules.check(renovate, code(5000)) == ([], [])


def test_an_unclosed_comment_hides_the_rest_and_fails_closed() -> None:
    body = BASE + "\n<!-- forgot to close\n\nReview rounds: 0\n"
    errors, _ = rules.check(pr(body), [])
    assert any("Review rounds" in e for e in errors)
