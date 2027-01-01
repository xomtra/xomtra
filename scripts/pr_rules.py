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
size exception is used and when the reported rounds exceed the review budget. Fails when
a changed workflow outside a required check's own workflow has a job that could report
that check (S229-3). Fails when a release pull request gives no evidence for the accepted
risk of prompt injection (ADR 144 point 8). Fails when it changes a file of the calculation
of the analyses (``evaluation_criteria.toml``) without the label ``analyzy`` (ADR 134, MOST 7).
Fails when the maintainer approved a pull request with the label ``security`` and no review
of theirs on that commit says "Checklist confirmed" (MOST 6.4).

Reads only the event payload, the PR's file list, the base branch's list of migrations,
the PR's changed test files, and for a change under .github/workflows/ the base branch's
required checks and the workflow files, and for the label ``security`` the reviews; needs
no secret.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any

# The module sits next to this script on the base branch; tests load the script by path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import xfail_rules

# ``spike``: code outside the releases (ADR 137), not counted among the others (ADR 136).
LABELS = ("analyzy", "gate-beta", "security", "infra", "spike")
# Renovate's dependency updates carry their own label and no template.
EXEMPT_LABELS = ("dependencies",)
# ... and only when Renovate opened them: anyone with triage rights can add a label.
RENOVATE = ("renovate[bot]", "mend-renovate[bot]")
DOD_HEADING = re.compile(r"^#{2,3}\s*Definition of done\b", re.IGNORECASE | re.MULTILINE)
SECURITY_HEADING = re.compile(r"^#{2,3}\s*Security impact\b", re.IGNORECASE | re.MULTILINE)
# The maintainer's account (.github/CODEOWNERS), as in ai_review.py.
OWNERS = ("xomtra-admin",)
# A line of its own in the text of the maintainer's review, and nothing else in it.
CONFIRMED = re.compile(r"^[ \t]*checklist confirmed[ \t]*\.?[ \t]*\r?$", re.I | re.M)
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
# ADR 144 point 8: a release with code of the migration phases M3, M4, M5 or M7 renews the
# evidence for the accepted risk of prompt injection.
RISK = re.compile(r"^[ \t]*Risk evidence:[ \t]*(\S.*)$", re.I | re.M)
RISK_NONE = re.compile(
    r"^no code of phases M3, M4, M5 or M7 since v\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)\.\d+)?\.?\s*$",
    re.I,
)
_REPO = r"https://github\.com/xomtra/xomtra/"
RISK_PARTS = {
    "the full SHA of the commit": re.compile(r"(?<![0-9a-f/])[0-9a-f]{40}\b"),
    "the link to the CI run of the boundary tests": re.compile(_REPO + r"actions/runs/\d+"),
    "the link to the pull request with the negative tests": re.compile(_REPO + r"pull/\d+"),
}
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
# S229-3: the ruleset requires a check by its name and GitHub Actions (app 15368), not by
# its workflow file, so a job of another workflow with the same name could report it.
WORKFLOWS = ".github/workflows/"
ACTIONS_APP = 15368
_KEY = re.compile(
    r"^(?P<ind> *)(?:(?P<plain>[A-Za-z0-9_][A-Za-z0-9_.-]*)"
    r"""|"(?P<dq>[^"\\]*)"|'(?P<sq>(?:[^']|'')*)')"""
    r"[ \t]*:(?:[ \t]+(?P<rest>.*))?$"
)
_COMPLEX = ("?", "<<", "&", "*", "{", "[", "-", "!", "|", ">", "%", "@", "`", "\t")
# ADR 134 point 2C: the files of the calculation, from the base branch like this script.
ANALYSIS_LABEL = "analyzy"
CRITERIA = Path(__file__).resolve().parent / "evaluation_criteria.toml"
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


def risk_rules(pr: dict[str, Any], body: str) -> list[str]:
    """Errors when a release pull request lacks the evidence of ADR 144 point 8. Whether the
    evidence is true, or the release has no such code, is for the maintainer to judge."""
    if not RELEASE_BRANCH.match((pr.get("head") or {}).get("ref") or ""):
        return []
    found = RISK.findall(COMMENT.sub("", body))
    if len(found) != 1:
        return [
            "A release needs exactly one line 'Risk evidence: ...' of the PR template (ADR 144)."
        ]
    if RISK_NONE.match(found[0]):
        return []
    missing = [name for name, pattern in RISK_PARTS.items() if not pattern.search(found[0])]
    return [f"The line 'Risk evidence:' lacks {name} (ADR 144)." for name in missing]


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


def analysis_rules(labels: set[str], files: list[dict[str, Any]]) -> list[str]:
    """An error when a file of the calculation changes, moves or goes without the label."""
    patterns = tomllib.loads(CRITERIA.read_text(encoding="utf-8"))["paths"]
    names = {f["filename"] for f in files} | {f.get("previous_filename") or "" for f in files}
    hit = sorted(n for n in names if any(fnmatch.fnmatchcase(n, p) for p in patterns))
    if not hit or ANALYSIS_LABEL in labels:
        return []
    return [
        f"{', '.join(hit[:5])}: part of the calculation of the analyses, add the label "
        f"`{ANALYSIS_LABEL}` (ADR 134, scripts/evaluation_criteria.toml)."
    ]


def checklist_rules(pr: dict[str, Any], reviews: list[dict[str, Any]]) -> list[str]:
    """The approval of a ``security`` pull request needs the checklist, before the merge.

    Without an approval there is nothing to merge, so nothing is missing yet. The approval
    starts pr-rules again; the confirmation counts only for the commit it was given on."""
    if "security" not in {label["name"] for label in pr.get("labels", [])}:
        return []
    mine = [
        r
        for r in reviews
        if (r.get("user") or {}).get("login") in OWNERS and r.get("commit_id") == pr["head"]["sha"]
    ]
    approved = any(r.get("state") == "APPROVED" for r in mine)
    confirmed = any(
        r.get("state") in ("APPROVED", "COMMENTED")
        and CONFIRMED.search(COMMENT.sub("", r.get("body") or ""))
        for r in mine
    )
    if not approved or confirmed:
        return []
    return [
        "Approved without the security checklist. Go through it, then submit one more review "
        "with the line `Checklist confirmed`; do not merge before that (MOST 6.4)."
    ]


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
    errors += risk_rules(pr, body)
    errors += analysis_rules(labels, files)
    more_errors, more_warnings = changelog_rules(pr, files)
    errors += more_errors
    warnings += more_warnings
    more_errors, more_warnings = review_rules(body, changed_lines(files))
    errors += more_errors
    warnings += more_warnings
    return errors, warnings


class UnreadableError(ValueError):
    """A workflow file the job names cannot be read from with certainty."""


def _scalar(rest: str) -> str:
    """The value of ``key: rest`` as one line; anything that is not a plain one-line
    scalar is unreadable (a check name hidden in YAML syntax must not pass)."""
    rest = rest.strip()
    if m := re.fullmatch(r'"([^"\\]*)"[ \t]*(?:#.*)?', rest):
        return m.group(1)
    if m := re.fullmatch(r"'((?:[^']|'')*)'[ \t]*(?:#.*)?", rest):
        return m.group(1).replace("''", "'")
    value = re.split(r"[ \t]#", rest, maxsplit=1)[0].strip()
    if not value or value.startswith((*_COMPLEX, '"', "'", "#", ":")):
        raise UnreadableError(f"value {rest!r} is not a plain one-line string")
    return value


def _key(line: str) -> tuple[int, str, str]:
    m = _KEY.match(line)
    if not m or line.lstrip().startswith(_COMPLEX):
        raise UnreadableError(f"line {line.strip()!r} is not a plain key")
    key = m["plain"] or m["dq"] or (m["sq"] or "").replace("''", "'")
    rest = m["rest"] or ""
    return len(m["ind"]), key, "" if rest.lstrip().startswith("#") else rest


def _pattern(text: str) -> re.Pattern[str]:
    """Check names a job name can give: an expression may give anything, and a matrix
    adds " (values)"."""
    # Where an expression ends is not read (a "}}" can sit inside a string), so
    # everything from the first expression on may be anything (S232-1).
    prefix, expression, _ = text.partition("${{")
    body = re.escape(prefix) + (".*" if expression else "")
    return re.compile(rf"\s*{body}\s*(?: \(.*\))?", re.IGNORECASE | re.DOTALL)


def _owns(name: str, check: str) -> bool:
    """Whether a job name of the base branch makes its workflow the home of ``check``:
    the same text, or an expression only inside a bracketed suffix after the same
    words (``contract (HA ${{ matrix.ha }})``). A name that an expression could turn
    into anything owns nothing, so a later change cannot hide a check there."""
    name = name.strip()
    if "${{" not in name:
        return name.lower() == check.lower()
    prefix = name.split("${{", 1)[0]
    return " (" in prefix and _pattern(name).fullmatch(check) is not None


def _lines(text: str) -> list[tuple[int, str]]:
    """(indent, line) of the lines that are not blank or comments, one YAML document."""
    if re.search("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u2028\u2029]", text):
        raise UnreadableError("control characters or other line breaks than CR and LF")
    lines = [
        (len(raw) - len(raw.lstrip(" ")), raw.rstrip())
        for raw in re.split(r"\r\n|\r|\n", text.removeprefix("\ufeff"))
        if raw.strip() and not raw.lstrip(" ").startswith("#")
    ]
    if lines and lines[0][1].startswith("%"):
        raise UnreadableError("YAML directives are not read")
    if lines and lines[0][1] == "---":
        lines = lines[1:]
    if any(re.match(r"(---|\.\.\.)(\s|$)", raw) for _, raw in lines):
        raise UnreadableError("more than one YAML document")
    if lines and any(ind < lines[0][0] for ind, _ in lines):
        raise UnreadableError("a line is left of the top level")
    return lines


def _job(lines: list[tuple[int, str]], i: int, job_ind: int) -> tuple[list[str], int]:
    """The ``name`` values of the job whose properties start at ``lines[i]``."""
    names: list[str] = []
    prop = lines[i][0] if i < len(lines) else job_ind
    while i < len(lines) and lines[i][0] > job_ind:
        ind, raw = lines[i]
        i += 1
        if ind < prop:
            raise UnreadableError(f"line {raw.strip()!r} is between two levels")
        if ind == prop:
            _, key, rest = _key(raw)
            if key.lower() == "name":
                names.append(_scalar(rest))
                if i < len(lines) and lines[i][0] > prop:
                    raise UnreadableError(f"a job name goes on to the next line: {raw.strip()!r}")
    return names, i


def job_names(text: str) -> dict[str, list[str]]:
    """Job id -> the id and every ``name`` of the job, as written.

    Reads plain block YAML as the workflows of this repository use it and raises
    UnreadableError for anything else: flow style, anchors, tags, quoted keys with
    escapes, multi-line names, a jobs key that is not plain.
    """
    lines = _lines(text)
    top = lines[0][0] if lines else 0
    jobs: dict[str, list[str]] = {}
    i = 0
    while i < len(lines):
        ind, raw = lines[i]
        i += 1
        if ind > top or _key(raw)[1] != "jobs":
            continue
        if _key(raw)[2]:
            raise UnreadableError("the jobs key has a value on its own line")
        job_ind = lines[i][0] if i < len(lines) else top
        while i < len(lines) and lines[i][0] > top:
            ind, raw = lines[i]
            if ind != job_ind:
                raise UnreadableError(f"line {raw.strip()!r} does not start a job")
            _, job, rest = _key(raw)
            if rest:
                raise UnreadableError(f"job {job!r} has a value on its own line")
            names, i = _job(lines, i + 1, job_ind)
            jobs.setdefault(job, []).extend([job, *names])
    return jobs


def workflow_rules(
    head: dict[str, str],
    base: dict[str, str],
    required: set[str],
) -> list[str]:
    """Errors for a changed workflow whose job could report a required check that its
    own workflows on the base branch report (S229-3). ``head`` and ``base`` map the path
    of a workflow file to its text."""
    owners: dict[str, set[str]] = {name: set() for name in required}
    for path, text in base.items():
        try:
            names = [n for job in job_names(text).values() for n in job]
        except UnreadableError:
            continue  # owns nothing: a job there that reports a check is flagged
        for check in required:
            if any(_owns(n, check) for n in names):
                owners[check].add(path)
    errors: list[str] = []
    if not required:
        # No required check read means the rules were not read as expected: refuse.
        errors.append(
            "pr-rules read no required check of GitHub Actions from the rules of the base "
            "branch, so it cannot check the workflow change (S229-3)."
        )
    for path in sorted(head):
        try:
            jobs = job_names(head[path])
        except UnreadableError as exc:
            errors.append(
                f"{path}: pr-rules cannot read its job names ({exc}); write the jobs as "
                "plain block YAML (S229-3)."
            )
            continue
        reporting = dict.fromkeys(required, 0)
        for job, names in jobs.items():
            patterns = [_pattern(n) for n in names]
            for name in sorted(required):
                if not any(p.fullmatch(name) for p in patterns):
                    continue
                reporting[name] += 1
                if path not in owners[name]:
                    own = ", ".join(sorted(owners[name])) or "none on the base branch"
                    errors.append(
                        f"{path}: job `{job}` could report the required check `{name}`, "
                        f"which belongs to {own}. Rename the job; moving a required check "
                        "to another workflow needs the maintainer (S229-3)."
                    )
        errors += _added_jobs(path, base.get(path, ""), reporting, owners)
    return errors


def _added_jobs(
    path: str, before: str, reporting: dict[str, int], owners: dict[str, set[str]]
) -> list[str]:
    """An owner workflow may not gain a job that could report its own check: a second
    job of that name could report it green."""
    errors: list[str] = []
    for name in sorted(reporting):
        was = _reporting(before, name)
        if path in owners[name] and reporting[name] > was:
            errors.append(
                f"{path}: {reporting[name]} jobs could report the required check `{name}`, "
                f"{was} on the base branch. A second job of that name could report it "
                "green; rename it (S229-3)."
            )
    return errors


def _reporting(text: str, name: str) -> int:
    """How many jobs of a base workflow could report the check ``name``."""
    try:
        jobs = job_names(text)
    except UnreadableError:
        return 0
    return sum(any(_pattern(n).fullmatch(name) for n in names) for names in jobs.values())


def changed_workflows(files: list[dict[str, Any]]) -> list[str]:
    """Added, changed and renamed workflow files of the pull request."""
    return [
        f["filename"]
        for f in files
        if f.get("status") != "removed"
        and f["filename"].startswith(WORKFLOWS)
        and f["filename"].lower().endswith((".yml", ".yaml"))
    ]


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


def pr_reviews(repo: str, number: int) -> list[dict[str, Any]]:
    """All reviews of the pull request, the oldest first."""
    url = f"https://api.github.com/repos/{repo}/pulls/{number}/reviews?per_page=100&page="
    reviews: list[dict[str, Any]] = []
    for page in range(1, 31):
        batch = _get(f"{url}{page}")
        reviews += batch
        if len(batch) < 100:
            return reviews
    raise RuntimeError("more than 3000 reviews; pr-rules reads no further")


def _get_text(url: str) -> str:
    req = urllib.request.Request(  # noqa: S310 - https URLs built from fixed parts
        url,
        headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github.raw+json",
            "User-Agent": "xomtra-pr-rules",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed https URL
        body: bytes = resp.read()
    return body.decode("utf-8")


def required_checks(repo: str, branch: str) -> set[str]:
    """Names of the checks of GitHub Actions the rulesets require on ``branch``."""
    url = f"https://api.github.com/repos/{repo}/rules/branches/{urllib.parse.quote(branch)}"
    names: set[str] = set()
    for page in range(1, 11):
        rules = _get(f"{url}?per_page=100&page={page}")
        for rule in rules:
            if rule.get("type") != "required_status_checks":
                continue
            for check in rule.get("parameters", {}).get("required_status_checks", []):
                if check.get("integration_id") in (None, ACTIONS_APP):
                    names.add(check["context"])
        if len(rules) < 100:
            return names
    raise RuntimeError("more than 1000 rules on the base branch; pr-rules reads no further")


def workflow_texts(repo: str, ref: str, paths: list[str] | None = None) -> dict[str, str]:
    """Text of the workflow files on ``ref``: ``paths``, or all of them."""
    root = f"https://api.github.com/repos/{repo}/contents/"
    query = "?ref=" + urllib.parse.quote(ref, safe="")
    if paths is None:
        paths = [
            e["path"]
            for e in _get(root + WORKFLOWS.rstrip("/") + query)
            if e.get("type") == "file" and e["path"].lower().endswith((".yml", ".yaml"))
        ]
    return {p: _get_text(root + urllib.parse.quote(p) + query) for p in paths}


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
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        # An empty or short ref would make GitHub serve the default branch instead.
        raise ValueError(f"not a full commit sha: {sha!r}")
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
    if "security" in {label["name"] for label in pr.get("labels", [])}:
        # An error reading the reviews fails the job: an unread approval is not a checked one.
        errors += checklist_rules(pr, pr_reviews(repo, pr["number"]))
    touched = [f["filename"] for f in files] + [f.get("previous_filename") or "" for f in files]
    if any(MIGRATION.match(name) for name in touched):
        # An error reading the base branch fails the job: unread numbers are not free.
        errors += migration_rules(files, base_migrations(repo, pr["base"]["ref"]))
    # ADR 120 point 4: the PR's own test files are parsed, never imported or run.
    # A missing head sha raises when a file is read: never the default branch instead.
    errors += xfail_rules.marker_errors(
        files, lambda path: head_file(repo, path, pr["head"]["sha"])
    )
    warnings += xfail_rules.removal_warnings(files)
    if "changed_files" not in pr:
        # The payload of a review event lacks the count: read the pull request itself.
        pr["changed_files"] = _get(f"https://api.github.com/repos/{repo}/pulls/{pr['number']}")[
            "changed_files"
        ]
    if len(files) < pr["changed_files"]:
        # GitHub lists at most 3000 files: an unlisted workflow is not a checked one.
        errors.append(
            f"The pull request changes {pr['changed_files']} files and GitHub lists only "
            f"{len(files)}, so pr-rules cannot check them all (S232-2). Split it."
        )
    if workflows := changed_workflows(files):
        # Any error reading GitHub fails the job: an unread workflow is not a safe one.
        errors += workflow_rules(
            workflow_texts(repo, pr["head"]["sha"], workflows),
            workflow_texts(repo, pr["base"]["sha"]),
            required_checks(repo, pr["base"]["ref"]),
        )
    for w in warnings:
        print(f"::warning::{w}")
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
