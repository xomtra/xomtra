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


def test_staging_gate_after_release() -> None:
    job = _load("staging.yml")["jobs"]["staging"]
    gate = " ".join(job["if"].split())
    assert "github.event_name != 'workflow_run'" in gate
    assert "github.event.workflow_run.conclusion == 'success'" in gate
    assert "github.event.workflow_run.event == 'push'" in gate
    assert "startsWith(github.event.workflow_run.head_branch, 'v')" in gate
    assert job["permissions"] == {"contents": "read"}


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


def test_publishing_the_draft_keeps_latest_off() -> None:
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    edits = re.findall(r"gh release edit [^\n]*", text)
    assert edits
    for line in edits:
        if "--draft=false" in line:
            assert "--latest=false" in line, line
