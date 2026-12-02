"""pr-rules: new migrations continue the numbers on the base branch (ADR 120)."""

from __future__ import annotations

import importlib.util
import json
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
rules = load("pr_rules_migrations", HERE.parent / "pr_rules.py")
ROOT = HERE.parent.parent
DIR = "packages/hacore/src/hacore/migrations"
AUDIT = {
    "0001_baseline.sql",
    "0002_time_zone.sql",
    "0003_time_zone_upgrade.sql",
    "0004_news.sql",
    "0005_time_zone_choice.sql",
}
BASE = {"audit": AUDIT, "ops": {"0001_baseline.sql"}}


def added(*names: str, status: str = "added") -> list[dict[str, Any]]:
    return [{"filename": f"{DIR}/{n}", "status": status} for n in names]


def test_next_free_number_passes() -> None:
    assert rules.migration_rules(added("audit/0006_news_setting.sql"), BASE) == []


def test_two_consecutive_new_migrations_pass() -> None:
    files = added("audit/0006_a.sql", "audit/0007_b.sql", "ops/0002_c.sql")
    assert rules.migration_rules(files, BASE) == []


def test_number_taken_on_base_fails() -> None:
    # The case of #203, #204 and #205: the first merged takes 0006, the others must move.
    errors = rules.migration_rules(added("audit/0005_session.sql"), BASE)
    assert len(errors) == 1
    assert "0005 of audit is already on the base branch" in errors[0]


def test_gap_fails() -> None:
    errors = rules.migration_rules(added("audit/0008_late.sql"), BASE)
    assert len(errors) == 1
    assert "number them [6] without a gap" in errors[0]


def test_two_new_with_one_number_fail() -> None:
    errors = rules.migration_rules(added("audit/0006_a.sql", "audit/0006_b.sql"), BASE)
    assert errors == ["Two new migrations of audit share a number: [6, 6]."]


def test_new_component_starts_at_one() -> None:
    assert rules.migration_rules(added("lake/0001_baseline.sql"), BASE) == []
    errors = rules.migration_rules(added("lake/0002_x.sql"), BASE)
    assert "number them [1] without a gap" in errors[0]


def test_renumbered_within_the_pr_counts_as_new() -> None:
    # The base branch has 0006 of another PR; this PR's own 0006 never was on it.
    # A PR moves its own (not merged) migration from 0006 to 0007 after #205 took 0006.
    files = [
        {
            "filename": f"{DIR}/audit/0007_session.sql",
            "previous_filename": f"{DIR}/audit/0006_session.sql",
            "status": "renamed",
        }
    ]
    assert (
        rules.migration_rules(files, {**BASE, "audit": AUDIT | {"0006_connector_user_seen.sql"}})
        == []
    )


@pytest.mark.parametrize("status", ["removed", "renamed"])
def test_migration_on_base_is_never_removed_or_renamed(status: str) -> None:
    if status == "removed":
        files = [{"filename": f"{DIR}/audit/0005_time_zone_choice.sql", "status": status}]
    else:
        files = [
            {
                "filename": f"{DIR}/audit/0006_time_zone_choice.sql",
                "previous_filename": f"{DIR}/audit/0005_time_zone_choice.sql",
                "status": status,
            }
        ]
    errors = rules.migration_rules(files, BASE)
    assert any("never removed or renamed" in e for e in errors)


def test_modified_and_other_files_are_ignored() -> None:
    files = [
        {"filename": f"{DIR}/audit/0005_time_zone_choice.sql", "status": "modified"},
        {"filename": f"{DIR}/audit/R_audit_retention.sql", "status": "added"},
        {"filename": f"{DIR}/lake.py", "status": "modified"},
        {"filename": "packages/hacore/tests/test_migrations.py", "status": "modified"},
    ]
    assert rules.migration_rules(files, BASE) == []


def test_pattern_matches_the_loader() -> None:
    # Same naming as hacore.migrations._VERSIONED, so nothing the loader runs is missed.
    loader = (ROOT / DIR / "__init__.py").read_text(encoding="utf-8")
    assert r'_VERSIONED = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")' in loader
    paths = sorted((ROOT / DIR).glob("*/*.sql"))
    assert paths, "no migrations found: the test would check nothing"
    for path in paths:
        name = path.relative_to(ROOT).as_posix()
        versioned = path.name[:4].isdigit()
        assert bool(rules.MIGRATION.match(name)) == versioned, name


def test_main_reads_the_base_branch_now(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """main() asks the API for the base branch's migrations, not the checked-out copy."""
    urls: list[str] = []
    listing = {
        f"/contents/{DIR}?ref=main": [
            {"type": "dir", "name": "audit"},
            {"type": "file", "name": "lake.py"},
        ],
        f"/contents/{DIR}/audit?ref=main": [
            {"type": "file", "path": f"{DIR}/audit/000{i}_x.sql"} for i in range(1, 7)
        ],
    }

    def fake_get(url: str) -> Any:
        urls.append(url)
        return next(v for k, v in listing.items() if url.endswith(k))

    monkeypatch.setattr(rules, "_get", fake_get)
    monkeypatch.setattr(rules, "pr_files", lambda repo, n: added("audit/0006_mine.sql"))
    event = {
        "repository": {"full_name": "o/r"},
        "pull_request": {
            "number": 7,
            "changed_files": 1,
            "labels": [{"name": "infra"}],
            "body": "## Definition of done\n\n## Security impact\n\nNo.\n\nReview rounds: 0\n",
            "base": {"ref": "main"},
            "head": {"ref": "x"},
        },
    }
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event), encoding="utf-8")
    assert rules.main(str(path)) == 1
    assert urls
    assert all("ref=main" in u for u in urls)


def test_main_skips_the_api_without_migrations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_get(url: str) -> Any:
        raise AssertionError("no API call expected")

    monkeypatch.setattr(rules, "_get", no_get)
    monkeypatch.setattr(
        rules, "pr_files", lambda repo, n: [{"filename": "README.md", "status": "modified"}]
    )
    event = {
        "repository": {"full_name": "o/r"},
        "pull_request": {
            "number": 7,
            "changed_files": 1,
            "labels": [{"name": "infra"}],
            "body": "## Definition of done\n\n## Security impact\n\nNo.\n\nReview rounds: 0\n",
            "base": {"ref": "main"},
            "head": {"ref": "x"},
        },
    }
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event), encoding="utf-8")
    assert rules.main(str(path)) == 0


def test_rename_onto_a_taken_number_fails() -> None:
    files = [
        {
            "filename": f"{DIR}/audit/0005_session.sql",
            "previous_filename": f"{DIR}/audit/0006_session.sql",
            "status": "renamed",
        }
    ]
    errors = rules.migration_rules(files, BASE)
    assert len(errors) == 1
    assert "0005 of audit is already on the base branch" in errors[0]


def run_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, files: list[dict[str, Any]], get: Any
) -> int:
    monkeypatch.setattr(rules, "_get", get)
    monkeypatch.setattr(rules, "pr_files", lambda repo, n: files)
    event = {
        "repository": {"full_name": "o/r"},
        "pull_request": {
            "number": 7,
            "changed_files": 1,
            "labels": [{"name": "infra"}],
            "body": "## Definition of done\n\n## Security impact\n\nNo.\n\nReview rounds: 0\n",
            "base": {"ref": "main"},
            "head": {"ref": "x"},
        },
    }
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event), encoding="utf-8")
    return int(rules.main(str(path)))


def listing(url: str) -> Any:
    if url.endswith(f"{DIR}?ref=main"):
        return [{"type": "dir", "name": "audit"}]
    return [{"type": "file", "path": f"{DIR}/audit/{n}"} for n in sorted(AUDIT)]


def test_main_catches_a_base_migration_renamed_to_a_repeatable_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The new name is not versioned, so the loader would silently stop running it.
    files = [
        {
            "filename": f"{DIR}/audit/R_time_zone_choice.sql",
            "previous_filename": f"{DIR}/audit/0005_time_zone_choice.sql",
            "status": "renamed",
        }
    ]
    assert run_main(monkeypatch, tmp_path, files, listing) == 1


def test_main_fails_when_the_base_branch_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def broken(url: str) -> Any:
        raise rules.urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    with pytest.raises(rules.urllib.error.HTTPError):
        run_main(monkeypatch, tmp_path, added("audit/0006_x.sql"), broken)
