#!/usr/bin/env python3
"""Rules every pull request meets (ADR 103, points 1 and 10). Standard library only.

    python3 scripts/pr_rules.py "$GITHUB_EVENT_PATH"

Fails when the PR has none of the work labels (ADR 099 counts them) or its description
lacks the definition of done of the PR template, when it edits CHANGELOG.md outside a
release branch or adds a fragment of changelog.d/ with a wrong name (ADR 105 point 3).
Fails when a new versioned migration does not continue the numbers of its component on
the base branch as it is now: a number used twice, a gap or a number already taken
(ADR 120). Fails when an xfail marker the PR adds or changes is not strict, names no
finding or expects any Exception (``xfail_rules.py``, ADR 120). Fails when the
description lacks the line "Review rounds: <n>", and when the change is larger than about
400 added and changed lines without tests and lock files and the section "Size exception"
gives no reason (ADR 121). Warns (does not fail) when product code changes without a
fragment, when a removed xfail marker comes with other changes of its test file, when a
size exception is used and when the reported rounds exceed the review budget.

Reads only the event payload, the PR's file list, the base branch's list of migrations
and the PR's changed test files; needs no secret.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any

# The module sits next to this script on the base branch; tests load the script by path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import xfail_rules

LABELS = ("analyzy", "gate-beta", "security", "infra")
# Renovate's dependency updates carry their own label and no template.
EXEMPT_LABELS = ("dependencies",)
# ... and only when Renovate opened them: anyone with triage rights can add a label.
RENOVATE = ("renovate[bot]", "mend-renovate[bot]")
DOD_HEADING = re.compile(r"^#{2,3}\s*Definition of done\b", re.IGNORECASE | re.MULTILINE)
SECURITY_HEADING = re.compile(r"^#{2,3}\s*Security impact\b", re.IGNORECASE | re.MULTILINE)
LINE_GOAL = 400
# ADR 121 (PRCAT 1.4): the author reports the rounds of the AI review in the description;
# 3 rounds with a blocking effect, 2 for a PR below 100 lines without tests.
ROUNDS = re.compile(r"^[ \t]*Review rounds:[ \t]*(\d+)\b", re.I | re.M)
SMALL_PR = 100
SIZE_HEADING = re.compile(r"^#{2,3}\s*Size exception\b[^\n]*$", re.IGNORECASE | re.MULTILINE)
NEXT_HEADING = re.compile(r"^#{1,3}\s", re.MULTILINE)
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
NO_REASON = {"", "none", "no", "n/a", "na", "-", "\u2013"}
# ADR 105 point 3: pull requests add changelog.d/<PR>.<kind>.md; only the release PR
# (branch release-X.Y.Z, docs/releasing.md) writes the changelogs themselves.
CHANGELOGS = ("CHANGELOG.md", "addon/xomtra/CHANGELOG.md")
RELEASE_BRANCH = re.compile(r"^release-\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)\.\d+)?$")
FRAGMENTS = "changelog.d/"
FRAGMENT = re.compile(
    r"^changelog\.d/(?:([1-9]\d*)\.(?:upgrade|added|changed|deprecated|removed|fixed|security)\.md"
    r"|README\.md|\.gitkeep)$"
)
# ADR 120: versioned migrations, numbered per component (hacore.migrations._VERSIONED).
MIGRATIONS = "packages/hacore/src/hacore/migrations/"
MIGRATION = re.compile(
    r"^packages/hacore/src/hacore/migrations/([a-z0-9_]+)/(\d{4})_[a-z0-9_]+\.sql$"
)
# Product code: a change here is usually user-visible and wants a fragment.
PRODUCT = ("services/", "packages/", "addon/", "deploy/")


def not_counted(path: str) -> bool:
    """Tests and lock files do not count toward the size goal."""
    p = PurePosixPath(path)
    return (
        "tests" in p.parts
        or p.name.startswith("test_")
        or p.name.endswith((".lock", "-lock.json"))
        or p.name in {"uv.lock", "package-lock.json", "CHANGELOG.md"}
    )


def changed_lines(files: list[dict[str, Any]]) -> int:
    """Added and changed lines (PRCAT 6.1): the files API counts a changed line once in
    ``additions`` (its new side) and once in ``deletions``; deletions alone do not count."""
    return sum(f.get("additions", 0) for f in files if not not_counted(f["filename"]))


def size_reason(body: str) -> str:
    """The text of the section "Size exception" without comments; "" when it gives none."""
    body = COMMENT.sub("", body)
    heading = SIZE_HEADING.search(body)
    if not heading:
        return ""
    rest = body[heading.end() :]
    end = NEXT_HEADING.search(rest)
    text = rest[: end.start() if end else len(rest)].strip()
    return "" if text.rstrip(".").strip().lower() in NO_REASON else text


def review_rules(body: str, lines: int) -> tuple[list[str], list[str]]:
    """(errors, warnings) of the review rounds and the size exception (ADR 121)."""
    errors: list[str] = []
    warnings: list[str] = []
    rounds = ROUNDS.search(COMMENT.sub("", body))
    if not rounds:
        errors.append(
            "The description lacks the line 'Review rounds: <n>' of the PR template (ADR 121): "
            "a number after it, at the start of a line, outside a comment."
        )
    else:
        budget = 2 if lines < SMALL_PR else 3
        if int(rounds.group(1)) > budget:
            warnings.append(
                f"Review rounds {int(rounds.group(1))} exceed the budget of {budget} "
                "(ADR 120/121): list further medium and low findings in the PR instead of "
                "fixing them; a high finding is always fixed."
            )
    if lines > LINE_GOAL:
        reason = size_reason(body)
        if not reason:
            errors.append(
                f"{lines} added and changed lines without tests: the goal is < {LINE_GOAL} "
                "(ADR 103). "
                "Split the PR, or give the reason under 'Size exception' (ADR 121)."
            )
        else:
            warnings.append(
                f"{lines} added and changed lines without tests, over the goal of "
                f"{LINE_GOAL}: size exception given ({reason.splitlines()[0][:120]})."
            )
    return errors, warnings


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


def migration_rules(files: list[dict[str, Any]], base: dict[str, set[str]]) -> list[str]:
    """Errors when the PR's new migrations do not continue the base branch (ADR 120).

    ``base`` maps a component (audit, ops, ...) to the file names of its versioned
    migrations on the base branch as it is now. Parallel PRs pick the next free number
    at the same time; whoever merges second renumbers. The check runs again on every
    push, so a branch brought up to date with the base sees the numbers taken since.
    """
    errors: list[str] = []
    added: dict[str, list[tuple[int, str]]] = {}
    for f in files:
        old = MIGRATION.match(f.get("previous_filename") or "")
        if f.get("status") == "removed":
            old = MIGRATION.match(f["filename"])
        if old and old.group(0).rsplit("/", 1)[1] in base.get(old.group(1), set()):
            errors.append(
                f"{old.group(0)} is on the base branch: a migration there is never removed "
                "or renamed (ADR 101, 120). Add a new one instead."
            )
        match = MIGRATION.match(f["filename"])
        if not match or f.get("status") not in ("added", "renamed", "copied"):
            continue
        added.setdefault(match.group(1), []).append((int(match.group(2)), f["filename"]))
    for component, new in sorted(added.items()):
        taken = {int(name[:4]) for name in base.get(component, set())}
        numbers = sorted(n for n, _ in new)
        clash = [(n, name) for n, name in sorted(new) if n in taken]
        for number, name in clash:
            errors.append(
                f"{name}: migration {number:04d} of {component} is already on the base "
                "branch. Take the next free number (ADR 120) and update the tests."
            )
        if len(set(numbers)) != len(numbers):
            errors.append(f"Two new migrations of {component} share a number: {numbers}.")
            continue
        start = max(taken, default=0) + 1
        expected = list(range(start, start + len(numbers)))
        if not clash and numbers != expected:
            errors.append(
                f"New migrations of {component} are {numbers}, the highest on the base branch "
                f"is {start - 1:04d}: number them {expected} without a gap (ADR 120)."
            )
    return errors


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
    more_errors, more_warnings = review_rules(body, changed_lines(files))
    errors += more_errors
    warnings += more_warnings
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


def _get(url: str) -> Any:
    req = urllib.request.Request(  # noqa: S310 - https URLs built from fixed parts
        url,
        headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "xomtra-pr-rules",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed https URL
        return json.load(resp)


def base_migrations(repo: str, ref: str) -> dict[str, set[str]]:
    """File names of the versioned migrations per component on ``ref`` as it is now."""
    root = f"https://api.github.com/repos/{repo}/contents/{MIGRATIONS.rstrip('/')}"
    query = "?ref=" + urllib.parse.quote(ref, safe="")
    numbers: dict[str, set[str]] = {}
    for entry in _get(root + query):
        if entry.get("type") != "dir":
            continue
        component = entry["name"]
        numbers[component] = set()
        for f in _get(f"{root}/{urllib.parse.quote(component)}{query}"):
            match = MIGRATION.match(f.get("path", ""))
            if match:
                numbers[component].add(f["path"].rsplit("/", 1)[1])
    return numbers


def head_file(repo: str, path: str, sha: str) -> str:
    """A file of the PR as it is on ``sha`` (a fork's commit is readable by its SHA)."""
    url = (
        f"https://api.github.com/repos/{repo}/contents/{urllib.parse.quote(path)}"
        f"?ref={urllib.parse.quote(sha, safe='')}"
    )
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github.raw+json",
            "User-Agent": "xomtra-pr-rules",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed https URL
        data: bytes = resp.read()
    return data.decode("utf-8")


def main(event_path: str) -> int:
    with open(event_path, encoding="utf-8") as fh:
        event = json.load(fh)
    pr = event["pull_request"]
    repo = event["repository"]["full_name"]
    files = pr_files(repo, pr["number"])
    errors, warnings = check(pr, files)
    touched = [f["filename"] for f in files] + [f.get("previous_filename") or "" for f in files]
    if any(MIGRATION.match(name) for name in touched):
        # An error reading the base branch fails the job: unread numbers are not free.
        errors += migration_rules(files, base_migrations(repo, pr["base"]["ref"]))
    # ADR 120 point 4: the PR's own test files are parsed, never imported or run.
    head = (pr.get("head") or {}).get("sha", "")
    errors += xfail_rules.marker_errors(files, lambda path: head_file(repo, path, head))
    warnings += xfail_rules.removal_warnings(files)
    for w in warnings:
        print(f"::warning::{w}")
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
