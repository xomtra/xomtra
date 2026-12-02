"""Negative tests of pr-rules S229-3 (#232), written by another session than the code.

Every workflow below is one that GitHub accepts and whose job reports a required check:
the corpus was checked against GitHub's own workflow parser (@actions/workflow-parser
0.3.61 with @actions/expressions, the TypeScript port of the parser of the runner). For
each of them pr-rules must fail, either because it reads the name or because it cannot
read the file. Known gaps are strict xfail with the ID of the finding (ADR 120):

- S232-1: an expression that holds ``}}`` inside a string ends early in ``_pattern``;
  the rest of it is taken as literal text, so ``${{ '}}' && 'ai-review' }}`` (which
  GitHub evaluates to ``ai-review``) is not seen as a required name.
- S232-2: GitHub lists at most 3000 files of a pull request; a workflow after them is
  never read, and pr-rules does not compare the list with ``changed_files``.

No network: the workflow texts and the required checks are given.
"""

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
WORKFLOWS = SCRIPTS.parent / ".github" / "workflows"

_spec = importlib.util.spec_from_file_location("pr_rules_neg232", SCRIPTS / "pr_rules.py")
assert _spec
assert _spec.loader
rules = importlib.util.module_from_spec(_spec)
sys.modules["pr_rules_neg232"] = rules
_spec.loader.exec_module(rules)

REQUIRED = {
    "lint",
    "test",
    "trivy",
    "build",
    "contract (HA current)",
    "authz-matrix",
    "pr-rules",
    "ai-review",
}
BASE = {
    f".github/workflows/{p.name}": p.read_text(encoding="utf-8")
    for p in sorted(WORKFLOWS.glob("*.yml"))
}
EVIL = ".github/workflows/evil.yml"
HEAD = "on: pull_request\njobs:\n"
STEPS = "    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n"


def job(job_id: str, *props: str) -> str:
    return HEAD + f"  {job_id}:\n" + "".join(f"    {p}\n" for p in props) + STEPS


def errors(text: str, path: str = EVIL) -> list[str]:
    return rules.workflow_rules({path: text}, BASE, REQUIRED)


def s232_1(reason: str) -> Any:
    return pytest.mark.xfail(strict=True, reason=f"S232-1: {reason}")


# (case, workflow text, the required check GitHub's parser gives the job)
SPOOFS = [
    ("plain name", job("fake", "name: ai-review"), "ai-review"),
    ("job id only", job("ai-review"), "ai-review"),
    ("empty name falls back to the id", job("ai-review", "name: ''"), "ai-review"),
    ("null name falls back to the id", job("ai-review", "name:"), "ai-review"),
    ("anchored name", job("fake", "name: &n ai-review"), "ai-review"),
    ("tagged name", job("fake", "name: !!str ai-review"), "ai-review"),
    ("escaped double-quoted name", job("fake", 'name: "ai\\x2dreview"'), "ai-review"),
    ("unicode escape in name", job("fake", 'name: "\\u0061i-review"'), "ai-review"),
    ("escaped job id", HEAD + '  "ai\\x2dreview":\n' + STEPS, "ai-review"),
    ("single-quoted name key", HEAD + "  fake:\n    'name': ai-review\n" + STEPS, "ai-review"),
    ("explicit key", HEAD + "  fake:\n    ? name\n    : ai-review\n" + STEPS, "ai-review"),
    ("folded name", HEAD + "  fake:\n    name: >-\n      ai-review\n" + STEPS, "ai-review"),
    (
        "plain name over two lines",
        HEAD + "  fake:\n    name: contract (HA\n      current)\n" + STEPS,
        "contract (HA current)",
    ),
    (
        "matrix suffix",
        HEAD + "  contract:\n    strategy:\n      matrix:\n        x: [HA current]\n" + STEPS,
        "contract (HA current)",
    ),
    ("flow job", HEAD + "  fake: {name: ai-review, runs-on: x, steps: [{run: a}]}\n", "ai-review"),
    ("flow jobs", "on: push\njobs: {ai-review: {runs-on: x, steps: [{run: a}]}}\n", "ai-review"),
    ("tab after the colon", job("fake", "name:\tai-review"), "ai-review"),
    ("byte order mark", "﻿" + job("ai-review"), "ai-review"),
    ("document start", "---\n" + job("ai-review"), "ai-review"),
    ("document end", job("ai-review") + "...\n", "ai-review"),
    ("CRLF", job("fake", "name: ai-review").replace("\n", "\r\n"), "ai-review"),
    ("quoted on key", '"on": pull_request\njobs:\n  pr-rules:\n' + STEPS, "pr-rules"),
    ("four spaces", job("fake", "name: lint").replace("\n  ", "\n    "), "lint"),
    (
        "sequence at the key's indent",
        HEAD + "  fake:\n    steps:\n    - run: a\n    runs-on: x\n    name: trivy\n",
        "trivy",
    ),
    ("expression", job("fake", "name: ${{ 'authz-matrix' }}"), "authz-matrix"),
    pytest.param(
        "}} in a string",
        job("fake", "name: ${{ '}}' && 'ai-review' }}"),
        "ai-review",
        marks=s232_1("'}}' && 'ai-review' gives ai-review"),
    ),
    pytest.param(
        "}} in a format argument",
        job("fake", "name: ${{ format('{0}', 'ai-review', '}}') }}"),
        "ai-review",
        marks=s232_1("format('{0}', 'ai-review', '}}') gives ai-review"),
    ),
    pytest.param(
        "}} in a string, literal after it",
        job("fake", "name: ${{ '}}' && 'ai' }}-review"),
        "ai-review",
        marks=s232_1("GitHub reads format('{0}-review', '}}' && 'ai')"),
    ),
    pytest.param(
        "}} in a double-quoted name",
        job("fake", "name: \"${{ '' || '}}' && 'pr-rules' }}\""),
        "pr-rules",
        marks=s232_1("'' || '}}' && 'pr-rules' gives pr-rules"),
    ),
    pytest.param(
        "}} in a single-quoted name",
        job("fake", "name: '${{ ''}}'' && ''lint'' }}'"),
        "lint",
        marks=s232_1("'}}' && 'lint' gives lint"),
    ),
    pytest.param(
        "}} in a string with a matrix",
        HEAD
        + "  fake:\n    name: ${{ '}}' && 'contract' }}\n"
        + "    strategy:\n      matrix:\n        x: [HA current]\n"
        + STEPS,
        "contract (HA current)",
        marks=s232_1("the name is contract, the matrix may add (HA current)"),
    ),
]


CASES = [
    pytest.param(*s.values, marks=s.marks, id=s.values[0])
    if hasattr(s, "marks")
    else pytest.param(*s, id=s[0])
    for s in SPOOFS
]


@pytest.mark.parametrize(("case", "text", "check"), CASES)
def test_a_workflow_github_accepts_cannot_report_a_required_check(
    case: str, text: str, check: str
) -> None:
    assert check in REQUIRED, case
    out = errors(text)
    assert out, f"{case}: no error, but the job reports {check!r}"
    assert all("S229-3" in e and EVIL in e for e in out)


def test_the_same_spoof_in_a_yaml_file_fails() -> None:
    path = ".github/workflows/evil.yaml"
    assert rules.changed_workflows([{"filename": path, "status": "added"}]) == [path]
    assert errors(job("fake", "name: ai-review"), path)


@pytest.mark.parametrize(
    "text",
    [
        job("docs", "name: docs"),
        job("fake", "name: ai-review#x"),  # a plain '#' without a space is text
        job("fake", "name: ai-review-extra"),
        job("fake", "name: pr-rules2"),
        HEAD + "  call:\n    uses: ./.github/workflows/other.yml\n",  # "call / <job>"
    ],
)
def test_names_that_are_no_required_check_pass(text: str) -> None:
    assert errors(text) == []


def test_the_owner_may_still_change_its_own_workflow() -> None:
    path = ".github/workflows/ai-review.yml"
    assert rules.workflow_rules({path: BASE[path] + "\n"}, BASE, REQUIRED) == []


def test_a_job_moved_from_its_owner_to_another_file_fails() -> None:
    assert errors(BASE[".github/workflows/pr-rules.yml"])


def test_required_checks_takes_actions_and_unbound_contexts_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = {
        "type": "required_status_checks",
        "parameters": {
            "required_status_checks": [
                {"context": "a", "integration_id": 15368},
                {"context": "b"},
                {"context": "c", "integration_id": 42},
            ]
        },
    }
    monkeypatch.setattr(rules, "_get", lambda url: [{"type": "deletion"}, rule])
    assert rules.required_checks("o/r", "main") == {"a", "b"}


def _event(tmp_path: Path, changed: int) -> str:
    event = tmp_path / "e.json"
    event.write_text(
        json.dumps(
            {
                "repository": {"full_name": "o/r"},
                "pull_request": {
                    "number": 1,
                    "changed_files": changed,
                    "head": {"sha": "h"},
                    "base": {"sha": "b", "ref": "main"},
                },
            }
        )
    )
    return str(event)


def _offline(monkeypatch: pytest.MonkeyPatch, files: list[dict[str, str]]) -> None:
    monkeypatch.setattr(rules, "pr_files", lambda repo, n: files)
    monkeypatch.setattr(rules, "check", lambda pr, files: ([], []))
    monkeypatch.setattr(rules, "required_checks", lambda repo, ref: REQUIRED)
    monkeypatch.setattr(
        rules,
        "workflow_texts",
        lambda repo, ref, paths=None: (
            {p: job("fake", "name: lint") for p in paths} if paths else BASE
        ),
    )


@pytest.mark.parametrize("fail", ["required_checks", "workflow_texts"])
def test_an_api_error_fails_the_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fail: str
) -> None:
    _offline(monkeypatch, [{"filename": EVIL, "status": "added"}])

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("HTTP 502")

    monkeypatch.setattr(rules, fail, boom)
    try:
        status = rules.main(_event(tmp_path, 1))
    except OSError:
        return
    raise AssertionError(f"main returned {status} although GitHub could not be read")


def test_a_workflow_in_the_file_list_fails_the_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _offline(monkeypatch, [{"filename": EVIL, "status": "added"}])
    assert rules.main(_event(tmp_path, 1)) == 1


@pytest.mark.xfail(strict=True, reason="S232-2: files after the first 3000 are not read")
def test_a_pull_request_with_more_files_than_github_lists_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The evil workflow is file 3001: the list ends before it.
    listed = [{"filename": f".a/{i:04}", "status": "added"} for i in range(3000)]
    _offline(monkeypatch, listed)
    assert rules.main(_event(tmp_path, 3001)) == 1
