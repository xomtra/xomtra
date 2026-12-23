#!/usr/bin/env python3
"""Keeps internal data out of the public repository (ADR 139, H5). Standard library only.

    python3 scripts/leak_scan.py --pre-push <remote>          # git hook, refs on stdin
    python3 scripts/leak_scan.py --range <base>..<head> [--event <payload.json>]   # CI
    python3 scripts/leak_scan.py --tree <commit>              # every file of a commit

Reads what the given commits add: lines, file names, messages, authors and, with
``--event``, the title, text and branch of the pull request. Every commit counts, not
only the final diff: a line removed by a later commit stays public. Three rules:

- ``denylist``: a string of the maintainer's list, kept outside the repository in
  XOMTRA_LEAK_DENYLIST (one per line, ``#`` starts a comment) or in the file that
  XOMTRA_LEAK_DENYLIST_FILE names; upper and lower case are the same;
- ``address``: an IP address outside the documentation ranges (RFC 5737, RFC 3849);
- ``internal-name``: a host name under a suffix of local networks (``.lan``, ...).

``leak_scan_allow.txt`` next to this script lists the example addresses and names the
other two rules accept; it never overrides the denylist. In CI it comes from the base
branch and its own new lines are checked like any other, so a pull request that adds an
entry fails: use a documentation range instead, an exception is the maintainer's decision.

The output names the commit, file, line and rule, **never the text found**: the log is
public too. Exit code 0 = clean, 1 = something found, 2 = not verified (no denylist, a
git error, any other failure). Both 1 and 2 stop the push and fail the check.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ALLOW = Path(__file__).resolve().with_name("leak_scan_allow.txt")
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
SHORTEST = 4  # a shorter entry of the denylist would match nearly every file
ALLOWED_NETS = [
    ipaddress.ip_network(n)
    for n in (
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "2001:db8::/32",
        "127.0.0.0/8",
        "0.0.0.0/32",
    )
]
# A letter or ``_`` may stand next to an address: ``\\n`` in a string, ``backup_<address>``.
IPV4 = re.compile(r"(?<!\d)(?<!\d\.)\d{1,3}(?:\.\d{1,3}){3}(?!\.?\d)")
# At least three groups, the first with four digits (not a time, a MAC or ``a::b``), or a
# short address that starts like a public (2000::/3) or a local one.
IPV6 = re.compile(
    r"(?<![0-9a-f:])(?:[0-9a-f]{4}(?::{1,2}[0-9a-f]{1,4}){2,7}(?:::)?"
    r"|(?:[23][0-9a-f]{3}|f[cd][0-9a-f]{2}|fe80)(?::{1,2}[0-9a-f]{1,4}){1,7}(?:::)?)(?![0-9a-f:])"
)
HOST = r"(?<![\w.-])(?:[a-z0-9_-]+\.)+"
ONLY_HOSTS = r"(?:home\.arpa|lan|corp|intra|localdomain)(?![a-z0-9])"
# These two are also words of code: in a line such a name ends there or before the extension
# of an export, ``self.local.x`` and ``self.local_x`` pass. In a path anything may follow.
WORDS = r"(?:local|internal)"
EXPORT = r"(?=\.(?:log|csv|tsv|txt|bak|sql|xlsx?|zip|gz|tar|tgz)\b|(?![\w-]|\.\w))"
# ``weather.home`` is an entity and ``Path.home`` code: a host only in a URL or with a port.
HOME = r"(?:(?<=://)(?:[a-z0-9_-]+\.)+home(?![a-z0-9-])|" + HOST + r"home(?=:\d))"
NAME = re.compile(f"{HOST}(?:{ONLY_HOSTS}|{WORDS}{EXPORT})|{HOME}")
URL_HOST = re.compile(r"://([^/\s\"]+)")
NAME_IN_PATH = re.compile(f"{HOST}(?:{ONLY_HOSTS}|{WORDS}(?![a-z0-9]))")
# Characters without a width, as copied from a web page or a document: every format
# character of Unicode (category Cf), and those that are ignored but have another category
# (joiner, Hangul fillers, Khmer vowels, Mongolian and other variation selectors).
IGNORED = "\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\ufe00-\ufe0f\U000e0000-\U000e0fff"
FORMAT = "".join(c for c in map(chr, range(sys.maxunicode + 1)) if unicodedata.category(c) == "Cf")
INVISIBLE = re.compile(f"[{IGNORED}{FORMAT}]")
HUNK = re.compile(rb"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class NotVerifiedError(Exception):
    """The scan could not run; the message holds nothing from the scanned text."""


def fold(text: str) -> str:
    return INVISIBLE.sub("", unicodedata.normalize("NFKC", text)).casefold()


def entries(text: str) -> list[str]:
    """The lines without comments (``#`` at the start or after a space) and a BOM."""
    lines = (re.split(r"(?:^|\s)#", line)[0] for line in text.replace("\ufeff", "").splitlines())
    return [line.strip() for line in lines if line.strip()]


def denylist() -> list[str]:
    text = os.environ.get("XOMTRA_LEAK_DENYLIST", "")
    name = os.environ.get("XOMTRA_LEAK_DENYLIST_FILE", "")
    if name:
        try:
            text += "\n" + Path(name).expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise NotVerifiedError("the denylist file cannot be read") from None
    denied = [fold(e) for e in entries(text)]
    if not denied:
        raise NotVerifiedError(
            "no denylist: set XOMTRA_LEAK_DENYLIST or XOMTRA_LEAK_DENYLIST_FILE "
            "(a pull request from a fork gets none, the maintainer checks it)"
        )
    if any(len(e) < SHORTEST for e in denied):
        raise NotVerifiedError(f"the denylist has an entry shorter than {SHORTEST} characters")
    return denied


class Scan:
    def __init__(self, denied: list[str], allowed: list[str]) -> None:
        self.denied = denied
        self.allowed = {fold(a) for a in allowed}
        self.found: list[str] = []

    def rules(self, text: str, *, skip: tuple[str, ...] = (), path: bool = False) -> list[str]:
        folded = fold(text)
        hits = ["denylist"] if any(d in folded for d in self.denied) else []
        candidates = [*IPV4.findall(folded), *IPV6.findall(folded)]
        if any(self.outside(c) for c in candidates):
            hits.append("address")
        names = (NAME_IN_PATH if path else NAME).findall(folded)
        if any(n not in self.allowed for n in names):
            hits.append("internal-name")
        return [hit for hit in hits if hit not in skip]

    def outside(self, candidate: str) -> bool:
        if ":" not in candidate:  # 192.000.002.001 is an address too, not for ipaddress
            candidate = ".".join(str(int(octet)) for octet in candidate.split("."))
        try:
            ip = ipaddress.ip_address(candidate)
        except ValueError:
            return False
        return candidate not in self.allowed and not any(ip in net for net in ALLOWED_NETS)

    def check(
        self, where: str, text: str, *, skip: tuple[str, ...] = (), path: bool = False
    ) -> None:
        rules = self.rules(text, skip=skip, path=path)
        self.found += [f"{where}: {rule}" for rule in rules]

    def shown(self, path: str) -> str:
        """The path for the log: hidden when it is a finding, without control characters."""
        return (
            "<file name hidden>"
            if self.rules(path, path=True)
            else re.sub(r"[^\w./+@ -]", "?", path)
        )


SETTINGS = ("-c", "core.quotePath=false", "-c", "log.showRoot=true")


def git(*args: str) -> bytes:
    # A local ``git replace`` would show another commit than the push sends.
    command = ["git", "--no-replace-objects", *SETTINGS, *args]
    run = subprocess.run(command, capture_output=True, check=False)  # noqa: S603
    if run.returncode:
        raise NotVerifiedError(f"git {args[0]} failed")  # stderr can name a branch or file
    return run.stdout


SINGLE_BYTE = ("cp1250", "iso-8859-2", "cp1252")


def text_of(raw: bytes) -> str:
    """The text, with every other reading when it is not UTF-8 (an export of Windows). A
    line of UTF-16 can start in the middle of a character, so both offsets are read."""
    text = raw.decode("utf-8", "replace")
    if "\ufffd" in text:
        text = "\n".join((text, *(raw.decode(code, "replace") for code in SINGLE_BYTE)))
    if b"\0" not in raw:
        return text
    wide = (raw[i:].decode(code, "replace") for i in (0, 1) for code in ("utf-16-le", "utf-16-be"))
    return "\n".join((text, text.replace("\0", ""), *wide))


def added(diff: bytes) -> Iterator[tuple[str, int, str]]:
    """(path, line, text) of the added lines. Counts the lines of a hunk, so an added
    line that looks like a header of the diff stays a line."""
    path, number, old, new = "?", 0, 0, 0
    for raw in diff.split(b"\n"):
        if old > 0 or new > 0:
            if raw.startswith(b"+"):
                yield path, number, text_of(raw[1:])
                number, new = number + 1, new - 1
            elif raw.startswith(b"-"):
                old -= 1
            elif not raw.startswith(b"\\"):
                old, new, number = old - 1, new - 1, number + 1
        elif raw.startswith(b"+++ "):
            path = text_of(raw[4:]).strip('\t"').removeprefix("b/")
        elif hunk := HUNK.match(raw):
            old, new = (int(hunk[i]) if hunk[i] is not None else 1 for i in (1, 3))
            number = int(hunk[2])


PLAIN = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames")
LINES = (*PLAIN, "--text", "-U0", "--src-prefix=a/", "--dst-prefix=b/")
NAMES = (*PLAIN, "--name-only", "-z")


def scan_diff(scan: Scan, label: str, diff: bytes, names: bytes) -> None:
    for name in filter(None, names.split(b"\0")):
        scan.check(f"{label} file name", text_of(name), path=True)
    for path, number, line in added(diff):
        where = f"{label} {scan.shown(path)}:{number}"
        if path == "uv.lock":  # full of versions with four parts: addresses only as hosts
            scan.check(where, " ".join(URL_HOST.findall(line)), skip=("denylist", "internal-name"))
            scan.check(where, line, skip=("address",))
        else:
            scan.check(where, line)


def scan_commits(scan: Scan, *revisions: str) -> int:
    commits = git("rev-list", "--parents", *revisions).decode().splitlines()
    for commit, *parents in map(str.split, commits):
        label = commit[:10]
        scan.check(
            f"{label} message or author",
            text_of(git("show", "-s", "--format=%an%n%ae%n%cn%n%ce%n%B", commit)),
        )
        # remerge: of a merge only what a person changed by hand. git has none for more than
        # two parents, there the difference from each of them is read.
        merges = "remerge" if len(parents) < 3 else "separate"
        show = ("show", "--format=", f"--diff-merges={merges}")
        scan_diff(scan, label, git(*show, *LINES, commit), git(*show, *NAMES, commit))
    return len(commits)


def scan_pushed(scan: Scan, remote: str, refs: str) -> int:
    count = 0
    for line in refs.splitlines():
        _, local, target, _ = line.split()
        if not local.strip("0"):
            continue  # a deleted branch
        scan.check("name of the branch or tag", target, path=True)
        while (kind := git("cat-file", "-t", local).strip()) == b"tag":
            tag = git("cat-file", "tag", local)
            scan.check("message of the tag", text_of(tag))
            local = tag.split(maxsplit=2)[1].decode()  # "object <id>", maybe another tag
        if kind != b"commit":
            raise NotVerifiedError("a pushed branch or tag does not lead to a commit")
        count += scan_commits(scan, local, "--not", f"--remotes={remote}")
    return count


def scan_event(scan: Scan, payload: dict[str, Any]) -> None:
    pr = payload["pull_request"]
    scan.check("title of the pull request", pr["title"])
    scan.check("name of the branch", pr["head"]["ref"], path=True)
    for number, line in enumerate((pr["body"] or "").splitlines(), 1):
        scan.check(f"text of the pull request:{number}", line)


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Search new commits for internal data.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--pre-push", metavar="REMOTE")
    mode.add_argument("--range", metavar="BASE..HEAD")
    mode.add_argument("--tree", metavar="COMMIT")
    parser.add_argument("--event", metavar="PAYLOAD")
    args = parser.parse_args(argv)
    scan = Scan(denylist(), entries(ALLOW.read_text(encoding="utf-8")))
    if args.pre_push:
        what = f"{scan_pushed(scan, args.pre_push, sys.stdin.read())} commits"
    elif args.range is not None:
        if not all(args.range.partition("..")):
            raise NotVerifiedError("the range needs both sides")
        what = f"{scan_commits(scan, args.range)} commits"
    else:
        ends = (EMPTY_TREE, args.tree)
        scan_diff(scan, "tree", git("diff", *LINES, *ends), git("diff", *NAMES, *ends))
        what = "every file"
    if args.event:
        scan_event(scan, json.loads(Path(args.event).read_text(encoding="utf-8")))
    for finding in scan.found:
        print(f"leak-scan: {finding}")
    if scan.found:
        print(
            f"leak-scan: {len(scan.found)} findings, stopped. The text is not shown on purpose. "
            "Use a placeholder and rewrite the commit before the push (docs/development.md)."
        )
        return 1
    print(f"leak-scan: clean ({what})")
    return 0


def main(argv: list[str]) -> int:
    try:
        return run(argv)
    except NotVerifiedError as err:
        print(f"leak-scan: not verified, {err}")
    except Exception as err:  # a traceback could show the text
        print(f"leak-scan: not verified, {type(err).__name__}")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
