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
    "leak-scan",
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


def test_the_home_of_each_required_check_is_pinned() -> None:
    """A change of which base workflow owns a check must show up here."""
    owners = {
        check: sorted(
            path
            for path, text in BASE.items()
            if any(rules._owns(n, check) for job in rules.job_names(text).values() for n in job)
        )
        for check in sorted(REQUIRED)
    }
    ci = [".github/workflows/ci.yml"]
    assert owners == {
        "ai-review": [".github/workflows/ai-review.yml"],
        "authz-matrix": ci,
        "build": ci,
        "contract (HA current)": ci,
        "leak-scan": [".github/workflows/leak-scan.yml"],
        "lint": ci,
        "pr-rules": [".github/workflows/pr-rules.yml"],
        "test": ci,
        "trivy": ci,
    }


@pytest.mark.parametrize(
    ("name", "check", "owns"),
    [
        ("ai-review", "ai-review", True),
        (" AI-Review ", "ai-review", True),
        ("ai-review (x)", "ai-review", False),
        ("${{ 'ai-review' }}", "ai-review", False),
        ("ai-${{ x }}", "ai-review", False),
        ("${{ x }} (HA current)", "contract (HA current)", False),
        ("contract (HA ${{ matrix.ha }})", "contract (HA current)", True),
        ("contract (${{ matrix.ha }})", "contract (HA current)", True),
        ("other (HA ${{ matrix.ha }})", "contract (HA current)", False),
        ("contract", "contract (HA current)", False),
    ],
)
def test_only_a_fixed_name_makes_a_workflow_the_home_of_a_check(
    name: str, check: str, owns: bool
) -> None:
    assert rules._owns(name, check) is owns


def test_a_base_workflow_with_an_expression_name_does_not_own_the_check() -> None:
    base = dict(BASE)
    base[NEW] = wf("  x:\n    name: ${{ github.event_name }}\n")
    assert rules.workflow_rules({NEW: wf("  x:\n    name: ai-review\n")}, base, REQUIRED)


def test_no_required_check_read_fails() -> None:
    out = rules.workflow_rules({NEW: wf("  docs:\n    x: 1\n")}, BASE, set())
    assert out
    assert "no required check" in out[0]


def test_required_checks_takes_only_github_actions_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    urls: list[str] = []
    answer = [
        {"type": "pull_request", "parameters": {}},
        {
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [
                    {"context": "ai-review", "integration_id": 15368},
                    {"context": "any-app"},
                    {"context": "other-app", "integration_id": 1},
                ]
            },
        },
        {
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [{"context": "lint", "integration_id": 15368}]
            },
        },
    ]
    monkeypatch.setattr(rules, "_get", lambda url: urls.append(url) or answer)
    assert rules.required_checks("o/r", "release/x") == {"ai-review", "any-app", "lint"}
    assert urls == ["https://api.github.com/repos/o/r/rules/branches/release/x?per_page=100&page=1"]


def test_required_checks_reads_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    other = {"type": "pull_request", "parameters": {}}
    checks = {
        "type": "required_status_checks",
        "parameters": {"required_status_checks": [{"context": "ai-review"}]},
    }
    pages = {1: [other] * 100, 2: [other, checks]}
    monkeypatch.setattr(rules, "_get", lambda url: pages[int(url.rsplit("=", 1)[1])])
    assert rules.required_checks("o/r", "main") == {"ai-review"}
    monkeypatch.setattr(rules, "_get", lambda url: [other] * 100)
    with pytest.raises(RuntimeError):
        rules.required_checks("o/r", "main")


def test_workflow_texts_reads_the_given_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = [
        {"type": "file", "path": ".github/workflows/a.yml"},
        {"type": "file", "path": ".github/workflows/README.md"},
        {"type": "dir", "path": ".github/workflows/sub"},
    ]
    monkeypatch.setattr(rules, "_get", lambda url: listing)
    monkeypatch.setattr(rules, "_get_text", lambda url: url)
    root = "https://api.github.com/repos/o/r/contents/"
    assert rules.workflow_texts("o/r", "abc") == {
        ".github/workflows/a.yml": root + ".github/workflows/a.yml?ref=abc"
    }
    assert rules.workflow_texts("o/r", "h", [".github/workflows/b.yml"]) == {
        ".github/workflows/b.yml": root + ".github/workflows/b.yml?ref=h"
    }


@pytest.mark.parametrize("broken", ["required_checks", "workflow_texts"])
def test_an_api_error_fails_the_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: str
) -> None:
    import json
    import urllib.error

    def fail(*args: object) -> None:
        raise urllib.error.URLError("down")

    monkeypatch.setattr(rules, "pr_files", lambda repo, n: [{"filename": NEW, "status": "added"}])
    monkeypatch.setattr(rules, "check", lambda pr, files: ([], []))
    monkeypatch.setattr(rules, "required_checks", lambda repo, ref: REQUIRED)
    monkeypatch.setattr(rules, "workflow_texts", lambda repo, ref, paths=None: {})
    monkeypatch.setattr(rules, broken, fail)
    event = tmp_path / "e.json"
    event.write_text(
        json.dumps(
            {
                "repository": {"full_name": "o/r"},
                "pull_request": {
                    "number": 1,
                    "head": {"sha": "h"},
                    "base": {"sha": "b", "ref": "main"},
                    "changed_files": 1,
                },
            }
        )
    )
    # Either way the job fails: an exception or a non-zero exit code.
    try:
        status = rules.main(str(event))
    except urllib.error.URLError:
        return
    assert status != 0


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
                    "changed_files": 1,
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


def test_an_owner_workflow_may_not_add_a_second_job_with_its_check_name() -> None:
    path = ".github/workflows/ci.yml"
    ci = BASE[path]
    assert rules.workflow_rules({path: ci + "  lint2:\n    name: lint\n"}, BASE, REQUIRED)
    out = rules.workflow_rules({path: ci + "  other:\n    name: lints\n"}, BASE, REQUIRED)
    assert out == []


def test_a_review_payload_without_changed_files_reads_the_pull_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    urls: list[str] = []
    monkeypatch.setattr(rules, "pr_files", lambda repo, n: [])
    monkeypatch.setattr(rules, "check", lambda pr, files: ([], []))
    monkeypatch.setattr(rules, "_get", lambda url: urls.append(url) or {"changed_files": count})
    event = tmp_path / "e.json"
    event.write_text(
        json.dumps(
            {
                "repository": {"full_name": "o/r"},
                "pull_request": {
                    "number": 7,
                    "head": {"sha": "h"},
                    "base": {"sha": "b", "ref": "main"},
                },
            }
        )
    )
    count = 0
    assert rules.main(str(event)) == 0
    assert urls == ["https://api.github.com/repos/o/r/pulls/7"]
    count = 3001
    assert rules.main(str(event)) == 1


def test_an_unreadable_changed_files_fails_the_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    monkeypatch.setattr(rules, "pr_files", lambda repo, n: [])
    monkeypatch.setattr(rules, "check", lambda pr, files: ([], []))
    monkeypatch.setattr(rules, "_get", lambda url: {})
    event = tmp_path / "e.json"
    event.write_text(
        json.dumps(
            {
                "repository": {"full_name": "o/r"},
                "pull_request": {
                    "number": 7,
                    "head": {"sha": "h"},
                    "base": {"sha": "b", "ref": "main"},
                },
            }
        )
    )
    with pytest.raises(KeyError):
        rules.main(str(event))
