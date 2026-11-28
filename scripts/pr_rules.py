#!/usr/bin/env python3
"""Rules every pull request meets (ADR 103, points 1 and 10). Standard library only.

    python3 scripts/pr_rules.py "$GITHUB_EVENT_PATH"

Fails when the PR has none of the work labels (ADR 099 counts them) or its description
lacks the definition of done of the PR template. Warns (does not fail) when the change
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
