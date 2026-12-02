"""Staging starts after Release (ADR 103 point 4, #246) and the release stays off latest.

release.yml publishes with GITHUB_TOKEN, whose events start no other workflow, so
staging.yml follows the completion of Release instead. These checks catch a renamed
workflow, a looser gate or a publish step that makes the release latest.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _load(name: str) -> dict:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    # PyYAML reads the key `on` as True.
    data["on"] = data.pop(True, data.get("on"))
    return data


def test_staging_follows_the_release_workflow_by_name() -> None:
    release = _load("release.yml")
    staging = _load("staging.yml")
    run = staging["on"]["workflow_run"]
    assert run["workflows"] == [release["name"]]
    assert run["types"] == ["completed"]


def test_release_runs_only_for_tags() -> None:
    release = _load("release.yml")
    assert set(release["on"]) == {"push"}
    assert release["on"]["push"] == {"tags": ["v*"]}


GATE = (
    "github.event_name != 'workflow_run' || "
    "(github.event.workflow_run.conclusion == 'success' && "
    "github.event.workflow_run.event == 'push' && "
    "startsWith(github.event.workflow_run.head_branch, 'v'))"
)


def test_staging_gate_after_release() -> None:
    # The exact expression: a changed operator or a dropped condition fails here.
    job = _load("staging.yml")["jobs"]["staging"]
    assert " ".join(job["if"].split()) == GATE
    assert job["permissions"] == {"contents": "read"}


def test_gate_prefix_matches_the_release_tags() -> None:
    # The gate's prefix `v` is the prefix of the only tags that start Release.
    tags = _load("release.yml")["on"]["push"]["tags"]
    assert tags == ["v*"]
    assert "head_branch, 'v')" in GATE


def test_staging_takes_the_tag_from_each_trigger() -> None:
    staging = _load("staging.yml")
    tag = staging["jobs"]["staging"]["env"]["TAG"]
    sources = (
        "github.event.release.tag_name",
        "github.event.workflow_run.head_branch",
        "inputs.tag",
    )
    for source in sources:
        assert source in tag
    # promote.yml finds the run of a tag by this name.
    assert staging["run-name"].startswith("staging ${{")
    text = (WORKFLOWS / "staging.yml").read_text(encoding="utf-8")
    assert "secrets." not in text


def _gh_release_commands(text: str, verb: str) -> list[str]:
    joined = re.sub(r"\s*\\\n\s*", " ", text)  # shell line continuations
    return re.findall(rf"gh release {verb} [^\n]*", joined)


def test_publishing_the_draft_keeps_latest_off() -> None:
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    creates = _gh_release_commands(text, "create")
    assert creates
    for line in creates:
        assert "--draft" in line, line
        assert '"${flags[@]}"' in line, line
    # Both values of the flags keep the draft off latest.
    for flags in re.findall(r"flags=\(([^)]*)\)", text):
        assert "--latest=false" in flags, flags
    edits = [e for e in _gh_release_commands(text, "edit") if "--draft=false" in e]
    assert edits
    for line in edits:
        assert "--latest=false" in line, line


def test_continued_lines_are_joined() -> None:
    # A flag on a continuation line still counts (negative case of the reader).
    text = 'gh release edit "$TAG" \\\n            --draft=false --latest=false\n'
    expected = ['gh release edit "$TAG" --draft=false --latest=false']
    assert _gh_release_commands(text, "edit") == expected


def test_promote_counts_the_run_after_release() -> None:
    # promote.yml accepts the staging run started by workflow_run, from main's file only.
    text = (WORKFLOWS / "promote.yml").read_text(encoding="utf-8")
    assert '(.event == \\"workflow_run\\" and .head_branch == \\"main\\")' in text
    assert '(.event == \\"workflow_dispatch\\" and .head_branch == \\"main\\")' in text
