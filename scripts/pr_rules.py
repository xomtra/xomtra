#!/usr/bin/env python3
"""Rules every pull request meets (ADR 103, points 1 and 10). Standard library only.

    python3 scripts/pr_rules.py "$GITHUB_EVENT_PATH"

Fails when the PR has none of the work labels (ADR 099 counts them) or its description
lacks the definition of done of the PR template, when it edits CHANGELOG.md outside a
release branch or adds a fragment of changelog.d/ with a wrong name (ADR 105 point 3).
Warns (does not fail) when product code changes without a fragment and when the change
is larger than about 400 lines without tests, lock files and generated files.

Reads only the event payload and the PR's file list; needs no secret.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from pathlib import PurePosixPath
from typing import Any

LABELS = ("analyzy", "gate-beta", "security", "infra")
# Renovate's dependency updates carry their own label and no template.
EXEMPT_LABELS = ("dependencies",)
# ... and only when Renovate opened them: anyone with triage rights can add a label.
RENOVATE = ("renovate[bot]", "mend-renovate[bot]")
DOD_HEADING = re.compile(r"^#{2,3}\s*Definition of done\b", re.IGNORECASE | re.MULTILINE)
SECURITY_HEADING = re.compile(r"^#{2,3}\s*Security impact\b", re.IGNORECASE | re.MULTILINE)
LINE_GOAL = 400
# ADR 105 point 3: pull requests add changelog.d/<PR>.<kind>.md; only the release PR
# (branch release-X.Y.Z, docs/releasing.md) writes the changelogs themselves.
CHANGELOGS = ("CHANGELOG.md", "addon/xomtra/CHANGELOG.md")
RELEASE_BRANCH = re.compile(r"^release-\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)\.\d+)?$")
FRAGMENTS = "changelog.d/"
FRAGMENT = re.compile(
    r"^changelog\.d/(?:([1-9]\d*)\.(?:upgrade|added|changed|deprecated|removed|fixed|security)\.md"
    r"|README\.md|\.gitkeep)$"
)
# Product code: a change here is usually user-visible and wants a fragment.
PRODUCT = ("services/", "packages/", "addon/", "deploy/")


def not_counted(path: str) -> bool:
    """Tests, lock files and generated files do not count toward the size goal."""
    p = PurePosixPath(path)
    return (
        "tests" in p.parts
        or p.name.startswith("test_")
        or p.name.endswith((".lock", "-lock.json"))
        or p.name in {"uv.lock", "package-lock.json", "CHANGELOG.md"}
    )


def changed_lines(files: list[dict[str, Any]]) -> int:
    return sum(
        f.get("additions", 0) + f.get("deletions", 0)
        for f in files
        if not not_counted(f["filename"])
    )


def changelog_rules(pr: dict[str, Any], files: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """(errors, warnings) of the CHANGELOG fragments (ADR 105 point 3)."""
    errors: list[str] = []
    warnings: list[str] = []
    # The branch name is chosen by the author: it only spares the release PR the error.
    # The maintainer's review of that PR is the gate.
    release = bool(RELEASE_BRANCH.match((pr.get("head") or {}).get("ref") or ""))
    # A rename or a deletion of a changelog counts as an edit of it.
    touched = {f["filename"] for f in files} | {
        f["previous_filename"] for f in files if f.get("previous_filename")
    }
    if not release:
        errors += [
            f"{n} is written by the release only: add changelog.d/<PR>.<kind>.md instead "
            "(changelog.d/README.md)."
            for n in CHANGELOGS
            if n in touched
        ]
    names = [f["filename"] for f in files if f.get("status") != "removed"]
    fragments = [n for n in names if n.startswith(FRAGMENTS)]
    for name in fragments:
        match = FRAGMENT.match(name)
        if not match:
            errors.append(
                f"{name}: name it changelog.d/<PR>.<kind>.md with kind upgrade, added, "
                "changed, deprecated, removed, fixed or security."
            )
        elif match.group(1) and int(match.group(1)) != pr.get("number"):
            warnings.append(f"{name}: the number is not this pull request (#{pr.get('number')}).")
    code = any(n.startswith(PRODUCT) and not not_counted(n) for n in names)
    if code and not fragments and not release:
        warnings.append(
            "Product code changes without a fragment in changelog.d/: add one for a "
            "user-visible change (ADR 105)."
        )
    return errors, warnings


def check(pr: dict[str, Any], files: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """(errors, warnings) for the pull request."""
    errors: list[str] = []
    warnings: list[str] = []
    labels = {label["name"] for label in pr.get("labels", [])}
    author = (pr.get("user") or {}).get("login")
    if labels & set(EXEMPT_LABELS) and author in RENOVATE:
        return errors, warnings
    if not labels & set(LABELS):
        errors.append(
            "Add one of the labels " + ", ".join(f"`{n}`" for n in LABELS) + " (ADR 099/103)."
        )
    body = pr.get("body") or ""
    if not DOD_HEADING.search(body):
        errors.append("The description lacks the section 'Definition of done' of the PR template.")
    if not SECURITY_HEADING.search(body):
        errors.append("The description lacks the section 'Security impact' of the PR template.")
    if "security" in labels and re.search(r"^- \[ \]", body, re.MULTILINE):
        warnings.append(
            "Unticked boxes in the description: the maintainer reviews PRs with the label "
            "`security` against the checklist before merge."
        )
    more_errors, more_warnings = changelog_rules(pr, files)
    errors += more_errors
    warnings += more_warnings
    lines = changed_lines(files)
    if lines > LINE_GOAL:
        warnings.append(
            f"{lines} changed lines without tests: the goal is < {LINE_GOAL} (ADR 103). "
            "Split the PR if you can."
        )
    return errors, warnings


def pr_files(repo: str, number: int) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for page in range(1, 31):  # GitHub lists at most 3000 files
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/pulls/{number}/files?per_page=100&page={page}",
            headers={
                "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "xomtra-pr-rules",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed https URL
            batch = json.load(resp)
        files += batch
        if len(batch) < 100:
            break
    return files


def main(event_path: str) -> int:
    with open(event_path, encoding="utf-8") as fh:
        event = json.load(fh)
    pr = event["pull_request"]
    files = pr_files(event["repository"]["full_name"], pr["number"])
    errors, warnings = check(pr, files)
    for w in warnings:
        print(f"::warning::{w}")
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
