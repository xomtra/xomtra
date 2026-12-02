"""pr-rules: no job outside a required check's own workflow may report that check
(S229-3). No network: the workflow texts and the required checks are given."""

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
WORKFLOWS = SCRIPTS.parent / ".github" / "workflows"

_spec = importlib.util.spec_from_file_location("pr_rules", SCRIPTS / "pr_rules.py")
assert _spec
assert _spec.loader
rules = importlib.util.module_from_spec(_spec)
sys.modules["pr_rules"] = rules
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
NEW = ".github/workflows/evil.yml"


def wf(jobs: str, head: str = "name: Evil\non: pull_request\n") -> str:
    return head + "jobs:\n" + jobs


def errors(head: dict[str, str]) -> list[str]:
    return rules.workflow_rules(head, BASE, REQUIRED)


def test_the_repository_workflows_are_readable_and_own_every_required_check() -> None:
    for text in BASE.values():
        rules.job_names(text)
    assert errors(dict(BASE)) == []


def test_unchanged_and_unrelated_workflows_pass() -> None:
    ok = wf(
        "  docs:\n    name: docs check\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: echo ai-review pr-rules lint\n"
    )
    assert errors({NEW: ok}) == []
    assert errors({".github/workflows/ci.yml": BASE[".github/workflows/ci.yml"]}) == []


@pytest.mark.parametrize(
    "jobs",
    [
        "  ai-review:\n    runs-on: ubuntu-latest\n",  # job id, no name
        "  x:\n    name: ai-review\n",
        "  x:\n    name: 'ai-review'\n",
        '  x:\n    name: "ai-review"  # spoof\n',
        "  x:\n    name: AI-Review\n",
        "  x:\n    name: ai-review   # trailing comment\n",
        "  x:\n    name: ${{ 'ai-review' }}\n",  # any expression may give the name
        "  x:\n    name: ai-${{ github.event_name }}\n",
        "  x:\n    name: pr-rules\n",
        "  x:\n    name: contract (HA ${{ matrix.ha }})\n",
        "  contract:\n    strategy:\n      matrix:\n        x: ['HA current']\n",
        "  x:\n    runs-on: ubuntu-latest\n    name: lint\n",
        "  'test':\n    runs-on: ubuntu-latest\n",
        '  "build":\n    runs-on: ubuntu-latest\n',
        "  ok:\n    name: fine\n  trivy:\n    name: trivy\n",
    ],
)
def test_a_job_that_could_report_a_required_check_fails(jobs: str) -> None:
    out = errors({NEW: wf(jobs)})
    assert out
    assert all("S229-3" in e and NEW in e for e in out)


def test_whole_file_indented_is_still_read() -> None:
    text = "".join("  " + line + "\n" for line in wf("  ai-review:\n    x: 1\n").splitlines())
    assert errors({NEW: text})


def test_a_required_check_added_to_another_original_workflow_fails() -> None:
    ci = BASE[".github/workflows/ci.yml"] + "  sneaky:\n    name: ai-review\n"
    out = errors({".github/workflows/ci.yml": ci})
    assert len(out) == 1
    assert "`ai-review`" in out[0]
    assert "ai-review.yml" in out[0]


def test_a_renamed_original_workflow_fails() -> None:
    assert errors({".github/workflows/review.yml": BASE[".github/workflows/ai-review.yml"]})


@pytest.mark.parametrize(
    "text",
    [
        "name: E\non: push\njobs: {ai-review: {runs-on: x}}\n",
        '{"on": "push", "jobs": {"ai-review": {}}}\n',
        "on: push\n? jobs\n: x\n",
        "on: push\njobs:\n  ? ai-review\n  : {runs-on: x}\n",
        "on: push\njobs:\n  ai-review: &a\n    runs-on: x\n",
        "on: push\njobs:\n  x: *a\n",
        "on: push\njobs:\n  x:\n    <<: *base\n",
        "on: push\njobs:\n  x:\n    name: !!str ai-review\n",
        "on: push\njobs:\n  x:\n    name: |\n      ai-review\n",
        "on: push\njobs:\n  x:\n    name: >-\n      ai-review\n",
        "on: push\njobs:\n  x:\n    name:\n      ai-review\n",
        "on: push\njobs:\n  x:\n    name: ai\n      -review\n",
        'on: push\njobs:\n  x:\n    name: "ai\\x2dreview"\n',
        'on: push\njobs:\n  "a\\x69-review":\n    runs-on: x\n',
        'on: push\n"jo\\x62s":\n  ai-review:\n    runs-on: x\n',
        'on: push\njobs:\n  x:\n    name: "ai-\n      review"\n',
        "on: push\njobs:\n  x:\n\tname: ai-review\n",
        "on: push\njobs:\n  x:\n    name: ai\u2028review\n",
        "on: push\n---\njobs:\n  ai-review:\n    runs-on: x\n",
        "%YAML 1.2\n---\non: push\njobs:\n  ai-review:\n    runs-on: x\n",
        "  on: push\njobs:\n  ai-review:\n    runs-on: x\n",
        "on: push\njobs:\n    a:\n      runs-on: x\n  ai-review:\n    runs-on: x\n",
        "on: push\njobs:\n  a:\n      runs-on: x\n    name: ai-review\n",
    ],
)
def test_yaml_the_check_cannot_read_fails(text: str) -> None:
    out = errors({NEW: text})
    assert out
    assert "cannot read" in out[0]


def test_an_unreadable_base_workflow_owns_nothing() -> None:
    base = dict(BASE)
    base[".github/workflows/ai-review.yml"] = "jobs: {ai-review: {}}\n"
    assert rules.workflow_rules(
        {".github/workflows/ai-review.yml": BASE[".github/workflows/ai-review.yml"]},
        base,
        REQUIRED,
    )


def test_changed_workflows_lists_only_workflow_files_that_stay() -> None:
    files = [
        {"filename": ".github/workflows/a.yml", "status": "added"},
        {"filename": ".github/workflows/b.yaml", "status": "modified"},
        {"filename": ".github/workflows/c.yml", "status": "renamed"},
        {"filename": ".github/workflows/d.yml", "status": "removed"},
        {"filename": ".github/workflows/README.md", "status": "added"},
        {"filename": "docs/x.yml", "status": "added"},
    ]
    assert rules.changed_workflows(files) == [
        ".github/workflows/a.yml",
        ".github/workflows/b.yaml",
        ".github/workflows/c.yml",
    ]


def test_main_reads_rules_and_workflows_only_for_a_workflow_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    calls: list[str] = []
    files: list[dict[str, str]] = []
    monkeypatch.setattr(rules, "pr_files", lambda repo, n: files)
    monkeypatch.setattr(rules, "check", lambda pr, files: ([], []))
    monkeypatch.setattr(
        rules, "required_checks", lambda repo, ref: calls.append("rules") or REQUIRED
    )

    def texts(repo: str, ref: str, paths: list[str] | None = None) -> dict[str, str]:
        calls.append(ref)
        return {NEW: wf("  ai-review:\n    x: 1\n")} if paths else BASE

    monkeypatch.setattr(rules, "workflow_texts", texts)
    event = tmp_path / "e.json"
    event.write_text(
        json.dumps(
            {
                "repository": {"full_name": "o/r"},
                "pull_request": {
                    "number": 1,
                    "head": {"sha": "h"},
                    "base": {"sha": "b", "ref": "main"},
                },
            }
        )
    )
    files[:] = [{"filename": "docs/a.md", "status": "modified"}]
    assert rules.main(str(event)) == 0
    assert calls == []
    files[:] = [{"filename": NEW, "status": "added"}]
    assert rules.main(str(event)) == 1
    assert calls == ["h", "b", "rules"]
