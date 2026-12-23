"""CHANGELOG fragments in changelog.d/ (ADR 105 point 3): the release and pr-rules."""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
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
rules = load("pr_rules", HERE.parent / "pr_rules.py")
# The release tests' copy of the repository (fixture `tree`) and their CHANGELOG.
base = load("test_release_base", HERE / "test_release.py")
release = base.release
tree = base.tree
CHANGELOG = base.CHANGELOG
_migrations = base._migrations

BODY = (
    "## Summary\n\nx\n\n## Definition of done\n\n- [x] Tests\n\n## Security impact\n\nNo.\n"
    "\nReview rounds: 0\n\nRisk evidence: no code of phases M3, M4, M5 or M7 since v0.11.0\n"
)


def pr(labels: list[str], body: str = BODY) -> dict[str, Any]:
    return {"labels": [{"name": n} for n in labels], "body": body}


def _fragment(tree: Path, name: str, text: str) -> Path:
    path = tree / release.FRAGMENTS / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_prepare_merges_the_fragments(tree: Path) -> None:
    """ADR 105 point 3: one file per PR and kind, merged by heading at the release."""
    _fragment(tree, "README.md", "How to write a fragment.\n")
    _fragment(tree, "12.fixed.md", "- A fix\n  over two lines.\n")
    _fragment(tree, "9.added.md", "Another thing.\n")
    _fragment(tree, "12.upgrade.md", "Back up before the upgrade.\n")
    version = release.Version.parse("0.2.0")
    changed = release.prepare(version, today=dt.date(2026, 12, 1), lock=False)
    release.check(version)

    assert release.notes(version) == (
        "### Upgrade notes\n\n- Upgrade note: Back up before the upgrade. (#12)\n\n"
        "### Added\n\n- Something new.\n- Another thing. (#9)\n\n"
        "### Fixed\n\n- A fix over two lines. (#12)"
    )
    assert sorted(p.name for p in (tree / release.FRAGMENTS).iterdir()) == ["README.md"]
    assert "changelog.d/9.added.md" in changed
    assert (
        "### Fixed\n\n- A fix over two lines. (#12)" in (tree / release.ADDON_CHANGELOG).read_text()
    )


def test_fragments_alone_make_a_release(tree: Path) -> None:
    changelog = (tree / "CHANGELOG.md").read_text(encoding="utf-8")
    (tree / "CHANGELOG.md").write_text(
        changelog.replace("### Added\n\n- Something new.\n\n", "", 1), encoding="utf-8"
    )
    with pytest.raises(release.ReleaseError, match="nothing under"):
        release.prepare(release.Version.parse("0.2.0"), lock=False)
    _fragment(tree, "3.security.md", "- Refuse X.\n")
    release.prepare(release.Version.parse("0.2.0"), today=dt.date(2026, 12, 1), lock=False)
    assert release.notes(release.Version.parse("0.2.0")) == "### Security\n\n- Refuse X. (#3)"


def test_a_prerelease_keeps_the_fragments_and_shows_them(tree: Path) -> None:
    fragment = _fragment(tree, "4.changed.md", "- Other.\n")
    version = release.Version.parse("0.2.0-rc.1")
    release.prepare(version, lock=False)
    release.check(version)
    assert fragment.exists()
    assert (tree / "CHANGELOG.md").read_text() == CHANGELOG
    assert release.notes(version) == "### Added\n\n- Something new.\n\n### Changed\n\n- Other. (#4)"


@pytest.mark.parametrize("name", ["12.feature.md", "x.added.md", "12.added.txt", "0.added.md"])
def test_a_misnamed_fragment_stops_the_release(tree: Path, name: str) -> None:
    _fragment(tree, name, "- Something.\n")
    with pytest.raises(release.ReleaseError, match=r"not <PR>\.<kind>\.md"):
        release.prepare(release.Version.parse("0.2.0"), lock=False)


def test_an_empty_fragment_stops_the_release(tree: Path) -> None:
    _fragment(tree, "5.fixed.md", "\n")
    with pytest.raises(release.ReleaseError, match="empty"):
        release.prepare(release.Version.parse("0.2.0"), lock=False)


def test_check_finds_a_fragment_left_behind(tree: Path) -> None:
    version = release.Version.parse("0.2.0")
    release.prepare(version, today=dt.date(2026, 12, 1), lock=False)
    _fragment(tree, "6.fixed.md", "- Late.\n")
    with pytest.raises(release.ReleaseError, match="not merged"):
        release.check(version)


def test_an_upgrade_fragment_is_the_upgrade_note(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _migrations(tree, {"audit/0001_baseline.sql": "", "audit/0002_new.sql": ""})
    monkeypatch.setattr(release, "tag_schema", lambda tag: {"audit": 1})
    # A fragment of another kind that mentions both words is no note.
    _fragment(tree, "7.changed.md", "- Upgrade test in CI, see docs/setup/backup.md.\n")
    with pytest.raises(release.ReleaseError, match=r"changelog\.d/<PR>\.upgrade\.md"):
        release.prepare(release.Version.parse("0.2.0"), lock=False)
    # An upgrade fragment that recommends no backup is no note either.
    upgrade = _fragment(tree, "7.upgrade.md", "The audit schema changes.\n")
    with pytest.raises(release.ReleaseError, match=r"changelog\.d/<PR>\.upgrade\.md"):
        release.prepare(release.Version.parse("0.2.0"), lock=False)
    upgrade.write_text("The audit schema changes: make a backup first.\n", encoding="utf-8")
    release.prepare(release.Version.parse("0.2.0"), lock=False)


def test_a_duplicate_heading_under_unreleased_stops_the_release(tree: Path) -> None:
    """Merging by heading must not drop the entries of a second block of the same name."""
    changelog = (tree / "CHANGELOG.md").read_text(encoding="utf-8")
    twice = "### Added\n\n- Something new.\n\n### Added\n\n- Again.\n\n"
    (tree / "CHANGELOG.md").write_text(
        changelog.replace("### Added\n\n- Something new.\n\n", twice, 1), encoding="utf-8"
    )
    _fragment(tree, "8.fixed.md", "- Fix.\n")
    with pytest.raises(release.ReleaseError, match="twice"):
        release.prepare(release.Version.parse("0.2.0"), lock=False)


def test_pr_rules_knows_the_kinds_of_the_release() -> None:
    for kind in release.FRAGMENT_KINDS:
        assert rules.FRAGMENT.match(f"changelog.d/1.{kind}.md"), kind
    assert not rules.FRAGMENT.match("changelog.d/1.other.md")


def _changed(*names: str, status: str = "modified") -> list[dict[str, Any]]:
    return [{"filename": n, "additions": 1, "deletions": 0, "status": status} for n in names]


def test_only_the_release_branch_writes_the_changelogs() -> None:
    """ADR 105 point 3: pull requests add fragments, the release PR merges them."""
    feature = {**pr(["infra"]), "number": 7, "head": {"ref": "claude/x"}}
    for name in ("CHANGELOG.md", "addon/xomtra/CHANGELOG.md"):
        errors, _ = rules.check(feature, _changed(name))
        assert any("release only" in e for e in errors)
    # A rename or a deletion is an edit too.
    renamed = [
        {**_changed("NOTES.md")[0], "status": "renamed", "previous_filename": "CHANGELOG.md"}
    ]
    for edit in (renamed, _changed("CHANGELOG.md", status="removed")):
        errors, _ = rules.check(feature, edit)
        assert any("release only" in e for e in errors)
    # Only release-X.Y.Z (or -rc.N) spares the release PR; it also gets no fragment warning.
    for ref in ("release-foo", "release-0.12", "release-0.12.0x", "xrelease-0.12.0"):
        errors, _ = rules.check({**feature, "head": {"ref": ref}}, _changed("CHANGELOG.md"))
        assert any("release only" in e for e in errors), ref
    removed = _changed("changelog.d/7.fixed.md", status="removed")
    version = _changed("CHANGELOG.md", "packages/hacore/pyproject.toml", "addon/xomtra/config.yaml")
    for ref in ("release-0.12.0", "release-0.12.0-rc.1"):
        release_pr = {**feature, "head": {"ref": ref}}
        assert rules.check(release_pr, version + removed) == ([], []), ref


def test_fragment_names_are_checked() -> None:
    feature = {**pr(["infra"]), "number": 7, "head": {"ref": "claude/x"}}
    good = _changed(
        "changelog.d/7.fixed.md",
        "changelog.d/7.upgrade.md",
        "changelog.d/README.md",
        "changelog.d/.gitkeep",  # release.py skips it too
    )
    assert rules.check(feature, good) == ([], [])
    for bad in ("changelog.d/7.feature.md", "changelog.d/fix.md", "changelog.d/7.fixed.txt"):
        errors, _ = rules.check(feature, _changed(bad))
        assert any("<PR>.<kind>.md" in e for e in errors), bad
    _, warnings = rules.check(feature, _changed("changelog.d/8.fixed.md"))
    assert any("not this pull request" in w for w in warnings)


def test_product_code_without_a_fragment_warns() -> None:
    feature = {**pr(["analyzy"]), "number": 7, "head": {"ref": "claude/x"}}
    errors, warnings = rules.check(feature, _changed("services/mcp-server/src/x.py"))
    assert not errors
    assert any("without a fragment" in w for w in warnings)
    code = _changed("services/mcp-server/src/x.py", "changelog.d/7.changed.md")
    assert rules.check(feature, code) == ([], [])
    assert rules.check(feature, _changed("docs/x.md")) == ([], [])
