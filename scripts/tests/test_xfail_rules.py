"""pr-rules: xfail markers are strict and name their finding (ADR 120 point 4, ADR 121)."""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
xfail = load("xfail_rules_under_test", HERE.parent / "xfail_rules.py")
TEST = "packages/hacore/tests/test_example.py"


def errors(source: str, lines: set[int] | None = None) -> list[str]:
    return xfail.file_errors(TEST, source, lines)


# --- the marker ----------------------------------------------------------------------

GOOD = """
import pytest

@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N189-1 (low): the export keeps the old name",
)
def test_a() -> None:
    assert False
"""


def test_strict_marker_with_finding_passes() -> None:
    assert errors(GOOD) == []


@pytest.mark.parametrize(
    "reason",
    ["N175-2 (low): …", "NEG-U1: …", "F3: names are refused", "S1 CTE scope", "see N204-1"],
)
def test_finding_ids_of_the_repo_pass(reason: str) -> None:
    source = (
        "import pytest\n"
        f"@pytest.mark.xfail(strict=True, raises=AssertionError, reason={reason!r})\n"
        "def t(): ...\n"
    )
    assert errors(source) == []


def test_f_string_reason_is_read() -> None:
    # The pattern of test_negative_admin_time_zone.py: applymarker with an f-string.
    source = (
        "import pytest\n"
        "def t(request, n):\n"
        "    request.applymarker(\n"
        "        pytest.mark.xfail(strict=True, raises=KeyError, reason=f'F3: {n} refused')\n"
        "    )\n"
    )
    assert errors(source) == []


def test_missing_strict_fails() -> None:
    (error,) = errors("import pytest\n@pytest.mark.xfail(reason='N1-1: x')\ndef t(): ...\n")
    assert "strict=True" in error
    assert error.startswith(f"{TEST}:2:")


def test_strict_false_fails() -> None:
    source = "import pytest\n@pytest.mark.xfail(strict=False, reason='N1-1: x')\ndef t(): ...\n"
    assert "strict=True" in errors(source)[0]


@pytest.mark.parametrize(
    "reason",
    ["'flaky on CI'", "'ADR 119 (proposal): the admin role'", "None", "REASON", "''"],
)
def test_reason_without_finding_fails(reason: str) -> None:
    source = f"import pytest\n@pytest.mark.xfail(strict=True, reason={reason})\ndef t(): ...\n"
    (error,) = errors(source)
    assert "name the finding" in error


def test_no_reason_fails() -> None:
    (error,) = errors("import pytest\n@pytest.mark.xfail(strict=True)\ndef t(): ...\n")
    assert "name the finding" in error


def test_missing_raises_fails() -> None:
    """Without raises= pytest expects any exception, a NameError or a typo included."""
    source = "import pytest\n@pytest.mark.xfail(strict=True, reason='S2: x')\ndef t(): ...\n"
    (error,) = errors(source)
    assert "raises=" in error


@pytest.mark.parametrize(
    "raises", ["Exception", "BaseException", "(ValueError, Exception)", "None"]
)
def test_raises_any_exception_fails(raises: str) -> None:
    source = (
        "import pytest\n"
        f"@pytest.mark.xfail(strict=True, raises={raises}, reason='S2: x')\n"
        "def t(): ...\n"
    )
    (error,) = errors(source)
    assert "raises=" in error


def test_bare_marker_fails() -> None:
    (error,) = errors("import pytest\n@pytest.mark.xfail\ndef t(): ...\n")
    assert "bare xfail" in error


def test_module_marker_and_param_marks_are_checked() -> None:
    source = (
        "import pytest\n"
        "from pytest import mark\n"
        "pytestmark = mark.xfail(strict=True)\n"
        "@pytest.mark.parametrize('x', [pytest.param(1, marks=pytest.mark.xfail(reason='x'))])\n"
        "def t(x): ...\n"
    )
    found = errors(source)
    assert len(found) == 2
    assert all("xfail marker" in e for e in found)


def test_imperative_xfail_fails() -> None:
    (error,) = errors("import pytest\ndef t():\n    pytest.xfail('N1-1: later')\n")
    assert "pytest.xfail() cannot be strict" in error


def test_all_problems_in_one_message() -> None:
    (error,) = errors("import pytest\n@pytest.mark.xfail(raises=Exception)\ndef t(): ...\n")
    assert "strict=True" in error
    assert "name the finding" in error
    assert "raises=" in error


def test_other_marks_and_names_are_ignored() -> None:
    source = (
        "import pytest\n"
        "xfail = 1\n"
        "@pytest.mark.skipif(True, reason='x')\n"
        "def test_xfail_name(): obj.xfail(); other.mark.skip\n"
    )
    assert errors(source) == []


def test_unparsable_file_fails() -> None:
    (error,) = errors("def (:\n")
    assert "does not parse" in error


# --- only what the PR touches ----------------------------------------------------------


def test_only_markers_on_added_lines_are_checked() -> None:
    source = (
        "import pytest\n"
        "@pytest.mark.xfail(reason='old')\n"  # line 2: not touched by the PR
        "def a(): ...\n"
        "@pytest.mark.xfail(\n"  # lines 4-7: the PR changes line 6
        "    strict=True,\n"
        "    reason='still no id',\n"
        ")\n"
        "def b(): ...\n"
    )
    assert errors(source, set()) == []
    assert errors(source, {3}) == []
    (error,) = errors(source, {6})
    assert error.startswith(f"{TEST}:4:")
    assert len(errors(source, None)) == 2


def test_a_form_feed_or_line_separator_is_no_line_break() -> None:
    """Python and git count only newlines; str.splitlines() would shift the numbers."""
    patch = "@@ -1,2 +1,3 @@\n a = 1\x0c b = 2\n c = '\u2028 d'\n+@pytest.mark.xfail(reason='x')"
    assert xfail.added_lines(patch) == {3}


def test_added_lines_of_a_patch() -> None:
    patch = (
        "@@ -1,3 +1,4 @@\n"
        " import pytest\n"
        "+@pytest.mark.xfail(strict=True)\n"
        " def a(): ...\n"
        "-x = 1\n"
        "@@ -20,2 +21,3 @@ def b():\n"
        " y = 2\n"
        "+z = 3\n"
        "+w = 4\n"
    )
    assert xfail.added_lines(patch) == {2, 22, 23}


def files(*entries: tuple[str, str | None, str]) -> list[dict[str, Any]]:
    out = []
    for name, patch, status in entries:
        f: dict[str, Any] = {"filename": name, "status": status}
        if patch is not None:
            f["patch"] = patch
        out.append(f)
    return out


BAD = "import pytest\n@pytest.mark.xfail(reason='x')\ndef t(): ...\n"


def test_marker_errors_read_only_changed_test_files() -> None:
    read: list[str] = []

    def reader(path: str) -> str:
        read.append(path)
        return BAD

    changed = files(
        (TEST, "@@ -0,0 +1,3 @@\n+a\n+b\n+c\n", "added"),
        ("packages/hacore/tests/test_gone.py", "@@ -1 +0,0 @@\n-a\n", "removed"),
        ("packages/hacore/tests/test_trimmed.py", "@@ -1,2 +1 @@\n a\n-b\n", "modified"),
        ("packages/hacore/src/hacore/x.py", "@@ -0,0 +1 @@\n+a\n", "added"),
        ("docs/xfail.md", "@@ -0,0 +1 @@\n+a\n", "added"),
    )
    found = xfail.marker_errors(changed, reader)
    assert read == [TEST]
    assert len(found) == 1


def test_file_without_patch_is_checked_whole() -> None:
    found = xfail.marker_errors(files((TEST, None, "modified")), lambda _: BAD)
    assert len(found) == 1


@pytest.mark.parametrize(
    ("path", "test"),
    [
        ("packages/hacore/tests/test_a.py", True),
        ("scripts/tests/conftest.py", True),
        ("testing/xomtra_testing/test_util.py", True),
        ("packages/hacore/src/hacore/tests.py", False),
        ("packages/hacore/tests/data.json", False),
    ],
)
def test_python_test_files(path: str, test: bool) -> None:
    assert xfail.is_python_test(path) is test


# --- removing a marker ----------------------------------------------------------------

REMOVE_ONLY = """@@ -455,10 +455,6 @@ def test_before():
     assert x


-@pytest.mark.xfail(
-    strict=True,
-    reason="N208-1 (medium): a row (the connector's) gives Admin",
-)
 def test_connector_alone_never_makes_an_admin() -> None:
     connect, db = pg
     run(connect, db)
"""


def test_removing_only_the_marker_does_not_warn() -> None:
    assert xfail.removal_warnings(files((TEST, REMOVE_ONLY, "modified"))) == []
    markers, other = xfail.split_removal(REMOVE_ONLY)
    assert len(markers) == 1
    assert "N208-1" in markers[0]
    assert other == 0


def test_removing_the_marker_and_changing_the_test_warns() -> None:
    patch = REMOVE_ONLY + "-    assert role == [(None,)]\n+    assert role == [('Reader',)]\n"
    (warning,) = xfail.removal_warnings(files((TEST, patch, "modified")))
    assert "Removing xfail N208-1" in warning
    assert "changes 2 lines outside the marker" in warning
    assert TEST in warning


def test_one_line_marker_and_param_marks() -> None:
    patch = (
        "@@ -1,4 +1,3 @@\n"
        "-@pytest.mark.xfail(strict=True, reason='S2: x')\n"
        " def t(): ...\n"
        "+# changed\n"
    )
    (warning,) = xfail.removal_warnings(files((TEST, patch, "modified")))
    assert "S2" in warning


def test_marker_without_id_still_warns() -> None:
    patch = "@@ -1,2 +1,1 @@\n-@pytest.mark.xfail(reason='flaky')\n-x = 1\n"
    (warning,) = xfail.removal_warnings(files((TEST, patch, "modified")))
    assert "without a finding ID" in warning


def test_blank_lines_and_other_files_do_not_count() -> None:
    patch = REMOVE_ONLY + "-\n+   \n"
    assert xfail.removal_warnings(files((TEST, patch, "modified"))) == []
    code = "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    changed = files((TEST, REMOVE_ONLY, "modified"), ("packages/hacore/src/x.py", code, "modified"))
    assert xfail.removal_warnings(changed) == []


def test_parenthesis_inside_the_reason_does_not_end_the_marker() -> None:
    patch = (
        "@@ -1,5 +1,1 @@\n"
        "-@pytest.mark.xfail(\n"
        '-    reason="F1: (unbalanced ) and \\" quote",  # )\n'
        "-    strict=True,\n"
        "-)\n"
        " def t(): ...\n"
    )
    markers, other = xfail.split_removal(patch)
    assert len(markers) == 1
    assert other == 0


def test_adding_a_marker_does_not_warn() -> None:
    patch = "@@ -1,1 +1,2 @@\n+@pytest.mark.xfail(strict=True, reason='S3: x')\n def t(): ...\n"
    assert xfail.removal_warnings(files((TEST, patch, "modified"))) == []


def test_a_removed_assert_that_mentions_xfail_is_a_change_of_the_test() -> None:
    patch = REMOVE_ONLY + "-    assert 'xfail' in out  # xfail\n"
    markers, other = xfail.split_removal(patch)
    assert len(markers) == 1
    assert other == 1
    (warning,) = xfail.removal_warnings(files((TEST, patch, "modified")))
    assert "changes 1 lines outside the marker" in warning


@pytest.mark.parametrize(
    "line",
    [
        "-@pytest.mark.xfail(strict=True, reason='S2: x')",
        "-@mark.xfail(strict=True, reason='S2: x')",
        "-pytestmark = pytest.mark.xfail(strict=True, reason='S2: x')",
        "-    pytest.param(1, marks=pytest.mark.xfail(strict=True, reason='S2: x')),",
        "-    pytest.xfail('S2: x')",
    ],
)
def test_every_marker_form_starts_a_marker(line: str) -> None:
    markers, other = xfail.split_removal("@@ -1,1 +1,0 @@\n" + line + "\n")
    assert len(markers) == 1
    assert other == 0


def test_a_changed_test_file_without_a_diff_warns() -> None:
    (warning,) = xfail.removal_warnings(files((TEST, None, "modified")))
    assert "gives no diff" in warning
    assert TEST in warning
    assert xfail.removal_warnings(files((TEST, None, "added"))) == []
    assert xfail.removal_warnings(files(("packages/hacore/src/x.py", None, "modified"))) == []


# --- configuration ----------------------------------------------------------------------


def test_pytest_runs_every_xfail_strict() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["tool"]["pytest"]["ini_options"]["xfail_strict"] is True


def test_pr_rules_ships_the_module_next_to_it() -> None:
    # pr-rules checks out only scripts/ of the base branch and imports the module from there.
    assert (HERE.parent / "xfail_rules.py").is_file()
    assert "import xfail_rules" in (HERE.parent / "pr_rules.py").read_text(encoding="utf-8")


# --- wired into pr-rules ------------------------------------------------------------------


def test_main_fails_on_a_new_loose_marker_and_warns_on_a_removal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    rules = load("pr_rules_xfail", HERE.parent / "pr_rules.py")
    other = "packages/hacore/tests/test_other.py"
    changed = files(
        (TEST, "@@ -0,0 +1,3 @@\n+a\n+b\n+c\n", "added"),
        (other, REMOVE_ONLY + "-    assert a\n+    assert b\n", "modified"),
    )
    asked: list[tuple[str, str]] = []

    def head_file(repo: str, path: str, sha: str) -> str:
        asked.append((path, sha))
        return BAD

    monkeypatch.setattr(rules, "pr_files", lambda repo, n: changed)
    monkeypatch.setattr(rules, "head_file", head_file)
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "repository": {"full_name": "o/r"},
                "pull_request": {
                    "number": 7,
                    "labels": [{"name": "infra"}],
                    "body": "## Definition of done\n## Security impact\nNo.\nReview rounds: 0",
                    "base": {"ref": "main"},
                    "head": {"ref": "x", "sha": "abc123"},
                    "changed_files": 2,
                },
            }
        ),
        encoding="utf-8",
    )
    assert rules.main(str(event)) == 1
    out = capsys.readouterr().out
    assert asked == [(TEST, "abc123"), (other, "abc123")]
    assert f"::error::{TEST}:2: xfail marker" in out
    assert out.count("::error::") == 1  # the old marker of test_other.py is not touched
    assert "::warning::Removing xfail N208-1" in out


@pytest.mark.parametrize("sha", ["", "abc123", "main", "A" * 40])
def test_head_file_reads_only_a_full_commit_sha(monkeypatch: pytest.MonkeyPatch, sha: str) -> None:
    """Never the default branch: GitHub serves it for an empty or other ref."""
    rules = load("pr_rules_head", HERE.parent / "pr_rules.py")
    opened: list[str] = []
    monkeypatch.setattr(rules.urllib.request, "urlopen", lambda req, **kw: opened.append(req))
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    with pytest.raises(ValueError, match="full commit sha"):
        rules.head_file("o/r", "tests/test_a.py", sha)
    assert opened == []


def test_head_file_asks_for_the_file_at_the_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = load("pr_rules_head_ok", HERE.parent / "pr_rules.py")
    sha = "a" * 40
    seen: list[Any] = []

    class Answer:
        def __enter__(self) -> Answer:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def read(self) -> bytes:
            return b"x = 1\n"

    def urlopen(req: Any, **kw: Any) -> Answer:
        seen.append(req)
        return Answer()

    monkeypatch.setattr(rules.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    assert rules.head_file("o/r", "tests/test a.py", sha) == "x = 1\n"
    (req,) = seen
    assert req.full_url == f"https://api.github.com/repos/o/r/contents/tests/test%20a.py?ref={sha}"
