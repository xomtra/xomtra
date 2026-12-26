#!/usr/bin/env python3
"""Release helper for xomtra (see docs/releasing.md). Standard library only.

    python3 scripts/release.py prepare 0.2.0        # release PR: versions, compose, CHANGELOG
    python3 scripts/release.py prepare 0.2.0-rc.1   # pre-release (beta channel)
    python3 scripts/release.py check v0.2.0         # tag matches the tree (release workflow)
    python3 scripts/release.py notes v0.2.0         # release notes from CHANGELOG.md
    python3 scripts/release.py image-tags v0.2.0    # image tags the release publishes
    python3 scripts/release.py schema               # schema versions: this tree, last tag

One version for the whole product: every package, service and image of a release
carries the same SemVer version. Tags are ``v<semver>``; Python packages get the
PEP 440 spelling of the same version (``0.2.0-rc.1`` -> ``0.2.0rc1``).

``prepare`` first reads from the GitHub API that the checked out commit is the tip of
``main`` and that its CI is green, and changes nothing otherwise (ADR 134). It works
without a token; GITHUB_TOKEN or GH_TOKEN is used when set (higher rate limit).
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

PYPROJECTS = (
    "packages/hacore/pyproject.toml",
    "services/ingest/pyproject.toml",
    "services/mcp-server/pyproject.toml",
)
# Files whose default image references follow the release version.
IMAGE_REFERENCES = (
    "deploy/compose/compose.yaml",
    "deploy/compose/.env.example",
)
IMAGES = ("xomtra-mcp", "xomtra-ingest", "xomtra-caddy")
# Install docs whose `VERSION=` line names the last final release (the compose archive
# to download); pre-releases leave them alone.
INSTALL_DOCS = ("docs/setup/docker.md",)
# Home Assistant add-on: the Supervisor pulls <image>:<version of config.yaml>.
ADDON_CONFIG = "addon/xomtra/config.yaml"
REGISTRY = "ghcr.io/xomtra"
CHANGELOG = "CHANGELOG.md"
# Home Assistant shows the add-on's own CHANGELOG.md with an update; it holds the last
# released versions of CHANGELOG.md.
ADDON_CHANGELOG = "addon/xomtra/CHANGELOG.md"
ADDON_CHANGELOG_VERSIONS = 5
# One file per pull request and kind of change, so parallel pull requests do not
# conflict in CHANGELOG.md (ADR 105 point 3). `prepare` merges them into the release.
FRAGMENTS = "changelog.d"
# Kind of a fragment -> heading in CHANGELOG.md, in the order of the headings.
FRAGMENT_KINDS = {
    "upgrade": "Upgrade notes",
    "added": "Added",
    "changed": "Changed",
    "deprecated": "Deprecated",
    "removed": "Removed",
    "fixed": "Fixed",
    "security": "Security",
}
_FRAGMENT = re.compile(rf"^([1-9]\d*)\.({'|'.join(FRAGMENT_KINDS)})\.md$")
_HEADING = re.compile(r"^### (.+)$", re.MULTILINE)
REPO_URL = "https://github.com/xomtra/xomtra"
API_URL = "https://api.github.com/repos/xomtra/xomtra"
# The CI of `main` that a release needs (ADR 134): the run of this workflow for the push.
CI_WORKFLOW = ".github/workflows/ci.yml"
# Required checks that run only on pull requests, so a commit of `main` has none of them;
# they passed before the merge.
PR_ONLY_CHECKS = frozenset({"ai-review", "leak-scan", "pr-rules"})
# Required checks that also run on `main`, but in a workflow of their own: once the ruleset
# names one, its run for the same commit must be green, too (ADR 145 point 9). Every other
# required check must be a job of the CI run.
OWN_WORKFLOW_CHECKS = {"evaluation": ".github/workflows/evaluation.yml"}
GITHUB_ACTIONS_APP = 15368
API_MAX_PAGES = 20

_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-(alpha|beta|rc)\.([1-9]\d*))?$")
_PEP440_PRE = {"alpha": "a", "beta": "b", "rc": "rc"}
_PYPROJECT_VERSION = re.compile(r'^version = "([^"]+)"$', re.MULTILINE)
_ADDON_VERSION = re.compile(r'^version: "([^"]+)"$', re.MULTILINE)
_IMAGE_REF = re.compile(rf"({re.escape(REGISTRY)}/(?:{'|'.join(IMAGES)})):([A-Za-z0-9._-]+)")
_DOCS_VERSION = re.compile(r"^VERSION=(\S+)$", re.MULTILINE)
_LINK_DEF = re.compile(r"^\[[^\]]+\]: \S+$\n?", re.MULTILINE)
_SECTION = re.compile(r"^## \[([^\]]+)\](.*)$", re.MULTILINE)
# Versioned schema (ADR 101): SQL migrations per component, Python steps of the lake.
MIGRATIONS = "packages/hacore/src/hacore/migrations"
LAKE_STEPS = f"{MIGRATIONS}/lake.py"
_MIGRATION_FILE = re.compile(r"^(?:.*/)?([a-z_]+)/(\d{4})_[a-z0-9_]+\.sql$")
_LAKE_STEP = re.compile(r"\bStep\((\d+),")
# What a release that changes the schema must say (ADR 101 point 4).
# An entry of [Unreleased] that is an upgrade note ("Upgrade note:" or "**Upgrade:**")
# and recommends a backup in the same entry; other text that mentions both words does
# not count.
_UPGRADE_NOTE = re.compile(r"\bupgrade(?: note)?:", re.IGNORECASE)
_BACKUP_NOTE = re.compile(r"\bback ?up", re.IGNORECASE)


def _entries(body: str) -> list[str]:
    """The entries of a CHANGELOG section: list items and paragraphs, with their wrapped lines."""
    entries: list[str] = []
    for line in body.splitlines():
        if line.startswith(("- ", "* ")) or (line and not line[0].isspace() and not entries):
            entries.append(line)
        elif not line.strip() or line.startswith("#"):
            entries.append("")
        elif entries and entries[-1]:
            entries[-1] += " " + line.strip()
        else:
            entries.append(line)
    return [e for e in entries if e]


def has_upgrade_note(body: str) -> bool:
    """True when one entry of the section is an upgrade note that recommends a backup."""
    return any(
        (m := _UPGRADE_NOTE.search(e)) and _BACKUP_NOTE.search(e, m.end()) for e in _entries(body)
    )


class ReleaseError(Exception):
    """The tree or the requested version is not releasable."""


@dataclass(frozen=True)
class Version:
    major: int
    minor: int
    patch: int
    pre_kind: str | None = None
    pre_number: int | None = None

    @classmethod
    def parse(cls, text: str) -> Version:
        match = _SEMVER.match(text.removeprefix("v"))
        if not match:
            raise ReleaseError(
                f"not a release version: {text!r} (expected X.Y.Z or X.Y.Z-rc.N, "
                "optionally prefixed with v)"
            )
        major, minor, patch, kind, number = match.groups()
        return cls(int(major), int(minor), int(patch), kind, int(number) if number else None)

    @property
    def prerelease(self) -> bool:
        return self.pre_kind is not None

    @property
    def core(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    @property
    def semver(self) -> str:
        return f"{self.core}-{self.pre_kind}.{self.pre_number}" if self.prerelease else self.core

    @property
    def pep440(self) -> str:
        if self.pre_kind is None:
            return self.core
        return f"{self.core}{_PEP440_PRE[self.pre_kind]}{self.pre_number}"

    @property
    def tag(self) -> str:
        return f"v{self.semver}"

    def image_tags(self) -> list[str]:
        """Image tags of this release; ``beta`` follows every release. ``latest`` (stable
        channel) is not among them: promote.yml moves it after the 24 h canary (ADR 103)."""
        if self.prerelease:
            return [self.semver, "beta"]
        tags = [self.core, f"{self.major}.{self.minor}"]
        if self.major > 0:
            tags.append(str(self.major))
        return [*tags, "beta"]


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _write(path: str, text: str) -> None:
    (ROOT / path).write_text(text, encoding="utf-8")


def _sections(changelog: str) -> dict[str, str]:
    """Body of every ``## [name]`` section of the changelog, keyed by name."""
    matches = list(_SECTION.finditer(changelog))
    bodies = {}
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(changelog)
        body = changelog[match.end() : end]
        # Link reference definitions at the end of the file are not part of a section.
        body = _LINK_DEF.sub("", body)
        bodies[match.group(1)] = body.strip()
    return bodies


def _has_entries(body: str) -> bool:
    return any(line.lstrip().startswith(("-", "*")) for line in body.splitlines())


@dataclass(frozen=True)
class Fragment:
    pr: int
    kind: str
    path: str
    text: str

    def entries(self) -> list[str]:
        """The fragment's entries as CHANGELOG list items, each with its pull request."""
        found = []
        for entry in _entries(self.text):
            text = re.sub(r"^[-*] ", "", entry).strip()
            if self.kind == "upgrade" and not _UPGRADE_NOTE.match(text):
                text = f"Upgrade note: {text}"
            found.append(f"- {text} (#{self.pr})")
        return found


def fragments() -> list[Fragment]:
    """The fragments in ``changelog.d/`` (its README excepted), in pull request order."""
    directory = ROOT / FRAGMENTS
    found = []
    for path in sorted(directory.iterdir()) if directory.is_dir() else []:
        if path.name in ("README.md", ".gitkeep"):
            continue
        match = _FRAGMENT.match(path.name)
        if not match:
            kinds = ", ".join(FRAGMENT_KINDS)
            raise ReleaseError(f"{FRAGMENTS}/{path.name}: not <PR>.<kind>.md with kind {kinds}")
        text = path.read_text(encoding="utf-8")
        fragment = Fragment(int(match[1]), match[2], f"{FRAGMENTS}/{path.name}", text)
        if not fragment.entries():
            raise ReleaseError(f"{fragment.path}: empty")
        found.append(fragment)
    return sorted(found, key=lambda f: (f.pr, list(FRAGMENT_KINDS).index(f.kind)))


def merge_fragments(changelog: str, found: list[Fragment]) -> str:
    """``changelog`` with the entries of ``found`` added under [Unreleased], by heading.

    Entries already under [Unreleased] stay first; a missing heading is added in the
    order of FRAGMENT_KINDS, other headings stay after them.
    """
    if not found:
        return changelog
    matches = list(_SECTION.finditer(changelog))
    start = next((m for m in matches if m.group(1) == "Unreleased"), None)
    if start is None:
        raise ReleaseError(f"{CHANGELOG}: no [Unreleased] section")
    following = [m for m in matches if m.start() > start.start()]
    end = following[0].start() if following else len(changelog)
    body = changelog[start.end() : end]
    # A last section ends where the link definitions begin.
    if not following and (link := _LINK_DEF.search(body)):
        end = start.end() + link.start()
        body = body[: link.start()]
    headings = list(_HEADING.finditer(body))
    intro = body[: headings[0].start()] if headings else body
    blocks: dict[str, str] = {}
    for i, match in enumerate(headings):
        stop = headings[i + 1].start() if i + 1 < len(headings) else len(body)
        heading = match.group(1).strip()
        if heading in blocks:
            raise ReleaseError(f"{CHANGELOG}: [Unreleased] has the heading '{heading}' twice")
        blocks[heading] = body[match.end() : stop].strip()
    for fragment in found:
        heading = FRAGMENT_KINDS[fragment.kind]
        old = blocks.get(heading, "")
        blocks[heading] = "\n".join(filter(None, [old, *fragment.entries()]))
    order = [h for h in FRAGMENT_KINDS.values() if h in blocks]
    order += [h for h in blocks if h not in order]
    parts = [intro.strip()] if intro.strip() else []
    parts += [f"### {h}\n\n{blocks[h]}" for h in order]
    merged = "\n\n" + "\n\n".join(parts) + "\n\n"
    return changelog[: start.end()] + merged + changelog[end:].lstrip("\n")


def _unreleased_changelog() -> str:
    """CHANGELOG.md as the next release will have it: with the fragments merged."""
    return merge_fragments(_read(CHANGELOG), fragments())


def _previous_tag(changelog: str, version: Version) -> str | None:
    for name in _sections(changelog):
        if name not in ("Unreleased", version.semver):
            return f"v{name}"
    return None


def _previous_stable_tag(changelog: str, version: Version) -> str | None:
    """The last stable release before ``version``: what users upgrade from (ADR 101).

    A pre-release is skipped, so a schema change that first shipped in an rc still
    needs the upgrade note of the stable release.
    """
    for name in _sections(changelog):
        if name not in ("Unreleased", version.semver) and "-" not in name:
            return f"v{name}"
    return None


def _move_unreleased(changelog: str, version: Version, today: dt.date) -> str:
    sections = _sections(changelog)
    if version.semver in sections:
        raise ReleaseError(f"{CHANGELOG} already has a section for {version.semver}")
    if not _has_entries(sections.get("Unreleased", "")):
        raise ReleaseError(f"{CHANGELOG}: nothing under [Unreleased] to release")
    previous = _previous_tag(changelog, version)
    changelog = changelog.replace(
        "## [Unreleased]",
        f"## [Unreleased]\n\n## [{version.semver}] - {today.isoformat()}",
        1,
    )
    # Compare links (Keep a Changelog) at the end of the file: Unreleased against the new
    # tag, the new version against the previous one, older links unchanged.
    old_links = [
        line.rstrip("\n")
        for line in _LINK_DEF.findall(changelog)
        if not line.startswith("[Unreleased]: ")
    ]
    changelog = _LINK_DEF.sub("", changelog).rstrip()
    links = [f"[Unreleased]: {REPO_URL}/compare/{version.tag}...HEAD"]
    if previous:
        links.append(f"[{version.semver}]: {REPO_URL}/compare/{previous}...{version.tag}")
    else:
        links.append(f"[{version.semver}]: {REPO_URL}/releases/tag/{version.tag}")
    return changelog + "\n\n" + "\n".join([*links, *old_links]) + "\n"


def addon_changelog(changelog: str) -> str:
    """The add-on's changelog: the last released sections of ``changelog``."""
    released = [
        (match.group(1), match.group(2).strip())
        for match in _SECTION.finditer(changelog)
        if match.group(1) != "Unreleased"
    ][:ADDON_CHANGELOG_VERSIONS]
    sections = _sections(changelog)
    parts = ["# Changelog"]
    for name, rest in released:
        parts.append(f"## {name} {rest}".rstrip() + "\n\n" + sections[name])
    parts.append(f"Older versions: {REPO_URL}/blob/main/CHANGELOG.md")
    return "\n\n".join(parts) + "\n"


def _set_install_docs(version: Version) -> list[str]:
    """Point the install docs at ``version``; returns the changed files."""
    changed = []
    for path in INSTALL_DOCS:
        text = _read(path)
        new, count = _DOCS_VERSION.subn(f"VERSION={version.semver}", text, count=1)
        if count != 1:
            raise ReleaseError(f"{path}: no VERSION= line")
        if new != text:
            _write(path, new)
            changed.append(path)
    return changed


def schema_versions(files: list[str], lake_steps: str | None) -> dict[str, int]:
    """Latest schema version of every component, from migration paths and lake.py."""
    versions: dict[str, int] = {}
    for path in files:
        if match := _MIGRATION_FILE.match(path):
            component, number = match.group(1), int(match.group(2))
            versions[component] = max(versions.get(component, 0), number)
    steps = [int(n) for n in _LAKE_STEP.findall(lake_steps or "")]
    if steps:
        versions["lake"] = max(steps)
    return versions


def tree_schema() -> dict[str, int]:
    root = ROOT / MIGRATIONS
    files = [str(p.relative_to(root)) for p in root.rglob("*.sql")] if root.exists() else []
    lake = ROOT / LAKE_STEPS
    return schema_versions(files, lake.read_text(encoding="utf-8") if lake.exists() else None)


def tag_schema(tag: str) -> dict[str, int]:
    """Schema versions at a tag (git); before ADR 101 there are none."""
    git = shutil.which("git")
    if git is None:
        raise ReleaseError("git not found: needed to compare the schema with the last release")
    known = subprocess.run(  # noqa: S603
        [git, "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if known.returncode != 0:
        raise ReleaseError(f"tag {tag} not found: run `git fetch --tags` first")
    listing = subprocess.run(  # noqa: S603
        [git, "ls-tree", "-r", "--name-only", tag, "--", MIGRATIONS],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    lake = subprocess.run(  # noqa: S603
        [git, "show", f"{tag}:{LAKE_STEPS}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return schema_versions(listing, lake.stdout if lake.returncode == 0 else None)


def schema_changes(before: dict[str, int], after: dict[str, int]) -> list[str]:
    return [
        f"{c} {before.get(c, 0)} -> {after[c]}"
        for c in sorted(after)
        if after[c] != before.get(c, 0)
    ]


def require_upgrade_note(
    changelog: str, version: Version, previous: Callable[[str], dict[str, int]] | None = None
) -> list[str]:
    """A release that changes the schema needs an upgrade note recommending a backup."""
    tag = _previous_stable_tag(changelog, version)
    if tag is None:
        return []
    changes = schema_changes((previous or tag_schema)(tag), tree_schema())
    body = _sections(changelog).get("Unreleased", "")
    if changes and not has_upgrade_note(body):
        raise ReleaseError(
            f"the schema changed since {tag} ({', '.join(changes)}): add an upgrade note "
            f"({FRAGMENTS}/<PR>.upgrade.md, or 'Upgrade note: ...' under [Unreleased] in "
            f"{CHANGELOG}) that recommends a backup before the upgrade (docs/releasing.md, ADR 101)"
        )
    return changes


def prepare(
    version: Version,
    *,
    today: dt.date | None = None,
    lock: bool = True,
    previous_schema: Callable[[str], dict[str, int]] | None = None,
) -> list[str]:
    """Set the release version everywhere; returns the changed files."""
    found = fragments()
    changelog = merge_fragments(_read(CHANGELOG), found)
    if not version.prerelease:
        require_upgrade_note(changelog, version, previous_schema)
    changed = []
    for path in PYPROJECTS:
        text = _read(path)
        new, count = _PYPROJECT_VERSION.subn(f'version = "{version.pep440}"', text, count=1)
        if count != 1:
            raise ReleaseError(f"{path}: no version line")
        if new != text:
            _write(path, new)
            changed.append(path)
    for path in IMAGE_REFERENCES:
        text = _read(path)
        new = _IMAGE_REF.sub(rf"\1:{version.semver}", text)
        if new != text:
            _write(path, new)
            changed.append(path)
    text = _read(ADDON_CONFIG)
    new, count = _ADDON_VERSION.subn(f'version: "{version.semver}"', text, count=1)
    if count != 1:
        raise ReleaseError(f"{ADDON_CONFIG}: no version line")
    if new != text:
        _write(ADDON_CONFIG, new)
        changed.append(ADDON_CONFIG)
    if not version.prerelease:
        changed += _set_install_docs(version)
        _write(CHANGELOG, _move_unreleased(changelog, version, today or dt.date.today()))
        changed.append(CHANGELOG)
        for fragment in found:
            (ROOT / fragment.path).unlink()
            changed.append(fragment.path)
        _write(ADDON_CHANGELOG, addon_changelog(_read(CHANGELOG)))
        changed.append(ADDON_CHANGELOG)
    if lock:
        uv = shutil.which("uv")
        if uv is None:
            raise ReleaseError("uv not found: run `uv lock` yourself before committing")
        subprocess.run([uv, "lock"], cwd=ROOT, check=True)  # noqa: S603
        changed.append("uv.lock")
    return changed


def _api(path: str) -> Any:
    """GET ``path`` of the repository from the GitHub API; any failure is a ReleaseError."""
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    request = urllib.request.Request(f"{API_URL}/{path}", headers=headers)  # noqa: S310 - fixed https URL
    if token := (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip():
        # http.client would print a value that it refuses.
        if not (token.isascii() and token.isprintable()):
            raise ReleaseError("GITHUB_TOKEN or GH_TOKEN holds characters that no token has")
        # Unredirected: a redirect never takes the token along.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed https URL
            source, answer = response.geturl(), json.load(response)
    except (OSError, http.client.HTTPException, ValueError) as err:
        raise ReleaseError(
            f"the CI of main is not verified, GitHub API {path}: {err} (nothing was changed; "
            "try again later, or set GITHUB_TOKEN when the rate limit is reached)"
        ) from err
    if source != request.full_url:
        raise ReleaseError(f"the CI of main is not verified, GitHub API {path}: redirected")
    return answer


def _api_pages(path: str, key: str | None = None) -> list[Any]:
    """All items of a paged list, up to the first empty page."""
    items: list[Any] = []
    for page in range(1, API_MAX_PAGES + 1):
        answer = _api(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        found = answer[key] if key else answer
        if not isinstance(found, list):
            raise TypeError(f"{path}: not a list")
        if not found:
            # A list of runs or jobs says how many there are; a missing one may be red.
            if key and answer["total_count"] != len(items):
                raise ValueError(f"{path}: {len(items)} of {answer['total_count']} listed")
            return items
        items += found
    raise ReleaseError(f"the CI of main is not verified, GitHub API {path}: too many pages")


def _head() -> str:
    git = shutil.which("git")
    if git is None:
        raise ReleaseError("git not found: needed to verify the CI of the checked out commit")
    head = subprocess.run(  # noqa: S603
        [git, "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    if head.returncode != 0:
        raise ReleaseError(f"git rev-parse HEAD: {head.stderr.strip()}")
    return head.stdout.strip()


def _green_jobs(sha: str, workflow: str, what: str) -> tuple[str, set[str]]:
    """The URL of the newest run of ``workflow`` for the push of ``sha`` to ``main`` and the
    names of its jobs; a ReleaseError unless the run and each of its jobs is green."""
    runs = [
        run
        for run in _api_pages(
            f"actions/runs?head_sha={sha}&branch=main&event=push", "workflow_runs"
        )
        if (run["path"], run["event"], run["head_branch"], run["head_sha"])
        == (workflow, "push", "main", sha)
    ]
    if not runs:
        raise ReleaseError(f"no {what} run of main for {sha}: wait for it")
    run = max(runs, key=lambda r: int(r["id"]))
    url = str(run["html_url"])
    if run["status"] != "completed":
        raise ReleaseError(
            f"the {what} of main for {sha} has not finished ({run['status']}): {url}"
        )
    if run["conclusion"] != "success":
        raise ReleaseError(
            f"the {what} of main for {sha} is not green ({run['conclusion']}): {url}"
        )

    jobs = _api_pages(f"actions/runs/{run['id']}/jobs?filter=latest", "jobs")
    if red := sorted(
        f"{j['name']} ({j['conclusion']})" for j in jobs if j["conclusion"] != "success"
    ):
        raise ReleaseError(f"jobs of the {what} of main are not green: {', '.join(red)}: {url}")
    return url, {job["name"] for job in jobs}


def _green_run(sha: str) -> str:
    tip = _api("git/ref/heads/main")["object"]["sha"]
    if sha != tip:
        raise ReleaseError(
            f"HEAD is {sha}, the tip of main on GitHub is {tip}: start the release branch "
            "from the current origin/main"
        )
    url, names = _green_jobs(sha, CI_WORKFLOW, "CI")
    required = {
        (check["context"], check.get("integration_id"))
        for rule in _api_pages("rules/branches/main")
        if rule["type"] == "required_status_checks"
        for check in rule["parameters"]["required_status_checks"]
    }
    if not required:
        raise ReleaseError("main has no required checks: its ruleset is off or not readable")
    green = names | PR_ONLY_CHECKS
    for name, workflow in OWN_WORKFLOW_CHECKS.items():
        if any(name == context for context, _ in required):
            green |= _green_jobs(sha, workflow, f"check {name}")[1] & {name}
    if missing := sorted(
        name for name, app in required if name not in green or app not in (None, GITHUB_ACTIONS_APP)
    ):
        raise ReleaseError(
            f"required checks without a green job in the CI of main: {', '.join(missing)}: {url} "
            "(a check that runs only on pull requests belongs to PR_ONLY_CHECKS, one with a "
            "workflow of its own to OWN_WORKFLOW_CHECKS)"
        )
    if not any(name.startswith("publish (") for name in names):
        raise ReleaseError(f"the CI of main has no publish job, so no images: {url}")
    return url


def require_green_main() -> str:
    """The URL of the green CI run of ``main`` for HEAD; a ReleaseError when HEAD is not the
    tip of ``main``, its CI is not green or that cannot be verified (ADR 134)."""
    sha = _head()
    try:
        return _green_run(sha)
    except (KeyError, TypeError, ValueError, AttributeError) as err:
        raise ReleaseError(
            f"the CI of main is not verified, unexpected answer of the GitHub API: {err!r}"
        ) from err


def _unmerged_fragments() -> list[str]:
    """A release leaves no fragment behind: `prepare` merges and removes them."""
    try:
        left = fragments()
    except ReleaseError as err:
        return [str(err)]
    return [f"{f.path}: not merged into {CHANGELOG}" for f in left]


def check(version: Version) -> None:
    """Fail unless the tree is exactly the release ``version`` (run on the tagged commit)."""
    problems = []
    for path in PYPROJECTS:
        match = _PYPROJECT_VERSION.search(_read(path))
        found = match.group(1) if match else None
        if found != version.pep440:
            problems.append(f"{path}: version {found!r}, expected {version.pep440!r}")
    for path in IMAGE_REFERENCES:
        for match in _IMAGE_REF.finditer(_read(path)):
            if match.group(2) != version.semver:
                problems.append(f"{path}: {match.group(0)} (expected :{version.semver})")
    addon = _ADDON_VERSION.search(_read(ADDON_CONFIG))
    if (addon.group(1) if addon else None) != version.semver:
        found = addon.group(1) if addon else None
        problems.append(f"{ADDON_CONFIG}: version {found!r}, expected {version.semver!r}")
    try:
        notes(version)
    except ReleaseError as err:
        problems.append(str(err))
    if not version.prerelease:
        for path in INSTALL_DOCS:
            match = _DOCS_VERSION.search(_read(path))
            if (match.group(1) if match else None) != version.semver:
                found = match.group(1) if match else None
                problems.append(f"{path}: VERSION={found}, expected {version.semver}")
        problems += _unmerged_fragments()
        addon_file = ROOT / ADDON_CHANGELOG
        found = addon_file.read_text(encoding="utf-8") if addon_file.exists() else ""
        if found != addon_changelog(_read(CHANGELOG)):
            problems.append(f"{ADDON_CHANGELOG}: not the last versions of {CHANGELOG}")
    if problems:
        raise ReleaseError(
            f"tree is not release {version.semver} "
            "(run `scripts/release.py prepare` in a PR):\n  " + "\n  ".join(problems)
        )


def notes(version: Version) -> str:
    """Release notes: the version's CHANGELOG section (pre-releases: [Unreleased] and
    the fragments)."""
    sections = _sections(_unreleased_changelog() if version.prerelease else _read(CHANGELOG))
    name = "Unreleased" if version.prerelease else version.semver
    body = sections.get(name, "")
    if not _has_entries(body):
        raise ReleaseError(f"{CHANGELOG}: no entries under [{name}]")
    return body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_prepare = sub.add_parser("prepare", help="set the version for a release PR")
    p_prepare.add_argument("version")
    p_prepare.add_argument("--no-lock", action="store_true", help="do not run `uv lock`")
    for name in ("check", "notes", "image-tags"):
        sub.add_parser(name).add_argument("version")
    sub.add_parser("schema", help="schema versions of this tree and of the last release")
    args = parser.parse_args(argv)
    try:
        if args.command == "schema":
            tag = _previous_stable_tag(_read(CHANGELOG), Version.parse("0.0.0"))
            now = tree_schema()
            print("this tree:", now)
            if tag:
                print(f"{tag}:", tag_schema(tag), "changes:", schema_changes(tag_schema(tag), now))
            return 0
        version = Version.parse(args.version)
        if args.command == "prepare":
            run = require_green_main()
            print(f"CI of main is green: {run}")
            for path in prepare(version, lock=not args.no_lock):
                print(f"updated {path}")
            print(
                f"\nNext: review CHANGELOG.md, open a PR 'Release {version.semver}' from the "
                f"branch release-{version.semver} (pr-rules) with the CI run {run} in its "
                f"text, squash-merge it, wait for the main CI to publish the images, then\n"
                f"  git switch main && git pull && "
                f"git tag -s {version.tag} -m 'xomtra {version.semver}' && "
                f"git push origin {version.tag}"
            )
        elif args.command == "check":
            check(version)
            print(f"tree is release {version.semver}")
        elif args.command == "notes":
            print(notes(version))
        else:
            print("\n".join(version.image_tags()))
    except ReleaseError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
