"""Rules for xfail markers in a pull request (ADR 120 point 4, ADR 121 point 2).

Used by ``pr_rules.py``; standard library only. A strict xfail records an open finding
of a review or of negative tests: the test fails today and turns red (XPASS) once the
finding is fixed, so the fix removes the marker in the same commit.

* ``marker_errors`` checks every xfail marker the PR adds or changes: it is a call with
  ``strict=True``, a ``reason`` naming the finding (``N189-1``, ``NEG-U1``, ``F3``,
  ``S1``) and ``raises=`` naming the exception (not ``Exception``, not left out). A
  bare ``@pytest.mark.xfail`` and the imperative ``pytest.xfail()`` are refused, they
  cannot be strict. Markers the PR does not touch
  are not checked.
* ``removal_warnings`` warns when a PR removes an xfail marker and changes anything else
  in the same test file: the commit that removes a marker changes only the marker, the
  expectation of a test changes only its author (ADR 121).

The file is parsed with ``ast``, never imported or run.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable
from pathlib import PurePosixPath
from typing import Any

# The ID of a finding: N<PR>-<n> or NEG-<x><n> (negative tests), F<n> (review), S<n>
# (security review). A lint, not a gate: the maintainer reads the reason.
FINDING = re.compile(r"\b[NFS](?:[A-Z]{0,3}-?[A-Z]?)?\d+(?:-\d+)?\b")
BROAD = {"Exception", "BaseException"}
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
# A marker starts with a decorator, ``mark.xfail`` or ``pytest.xfail(``: a removed assert
# that only mentions the word stays a change of the test.
MARK_START = re.compile(r"^\s*@[\w.]*\bxfail\b|\bmark\.xfail\b|\bpytest\.xfail\s*\(")


def is_python_test(path: str) -> bool:
    p = PurePosixPath(path)
    return p.suffix == ".py" and ("tests" in p.parts or p.name.startswith("test_"))


def added_lines(patch: str) -> set[int]:
    """Line numbers in the new file of the lines a unified diff adds."""
    lines: set[int] = set()
    new = 0
    for line in patch.split("\n"):
        hunk = HUNK.match(line)
        if hunk:
            new = int(hunk.group(1))
        elif line.startswith("+"):
            lines.add(new)
            new += 1
        elif line.startswith(" "):
            new += 1
    return lines


def _is_xfail(node: ast.expr) -> bool:
    """``pytest.mark.xfail`` / ``mark.xfail``, however ``pytest`` is imported."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "xfail"
        and (
            (isinstance(node.value, ast.Attribute) and node.value.attr == "mark")
            or (isinstance(node.value, ast.Name) and node.value.id == "mark")
        )
    )


def _is_imperative(node: ast.expr) -> bool:
    """``pytest.xfail(...)``: fails the test at once, there is nothing to be strict."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "xfail"
        and isinstance(node.value, ast.Name)
        and node.value.id == "pytest"
    )


def _text(node: ast.expr | None) -> str | None:
    """The literal text of a reason: a string, an f-string's fixed parts, or a sum."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        if left is not None or right is not None:
            return (left or "") + (right or "")
    return None


def _names(node: ast.expr) -> Iterable[str]:
    if isinstance(node, ast.Tuple):
        for elt in node.elts:
            yield from _names(elt)
    elif isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.Attribute):
        yield node.attr


def _problems(call: ast.Call) -> list[str]:
    keywords = {k.arg: k.value for k in call.keywords if k.arg}
    problems: list[str] = []
    strict = keywords.get("strict")
    if not (isinstance(strict, ast.Constant) and strict.value is True):
        problems.append("set strict=True")
    reason = keywords.get("reason")
    if reason is None and call.args:
        # xfail(condition, reason=...) or the deprecated xfail("reason").
        reason = call.args[-1] if len(call.args) > 1 or _text(call.args[0]) else None
    text = _text(reason)
    if text is None or not FINDING.search(text):
        problems.append("name the finding in reason (N…, F…, S…: 'N189-1: …')")
    raises = keywords.get("raises")
    if raises is None or _is_none(raises) or BROAD & set(_names(raises)):
        # Without raises= pytest expects any exception, a NameError or a typo included.
        problems.append(
            "name the exception of the finding in raises= (not Exception, not left out)"
        )
    return problems


def _is_none(node: ast.expr) -> bool:
    """``raises=None`` is pytest's default: any exception."""
    return isinstance(node, ast.Constant) and node.value is None


def file_errors(path: str, source: str, lines: set[int] | None) -> list[str]:
    """Errors of the xfail markers in ``source`` that touch ``lines`` (None: all)."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        return [f"{path}: cannot read the xfail markers, the file does not parse ({exc.msg})."]
    errors: list[str] = []
    calls: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            calls.add(id(node.func))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call | ast.Attribute):
            continue
        start = node.lineno
        end = node.end_lineno or start
        if lines is not None and not lines & set(range(start, end + 1)):
            continue
        where = f"{path}:{start}"
        if isinstance(node, ast.Call) and _is_imperative(node.func):
            errors.append(
                f"{where}: pytest.xfail() cannot be strict, use "
                "@pytest.mark.xfail(strict=True, reason=…) (ADR 120)."
            )
        elif isinstance(node, ast.Call) and _is_xfail(node.func):
            problems = _problems(node)
            if problems:
                errors.append(f"{where}: xfail marker: " + "; ".join(problems) + " (ADR 120).")
        elif isinstance(node, ast.Attribute) and _is_xfail(node) and id(node) not in calls:
            errors.append(
                f"{where}: a bare xfail marker; use "
                "@pytest.mark.xfail(strict=True, reason='N…: …') (ADR 120)."
            )
    return errors


def marker_errors(files: list[dict[str, Any]], read: Callable[[str], str]) -> list[str]:
    """Errors of the xfail markers the PR adds or changes.

    ``read(path)`` returns the file as it is on the PR's head. A file without a patch
    (GitHub leaves it out of large diffs) is checked whole.
    """
    errors: list[str] = []
    for f in files:
        path = f["filename"]
        if f.get("status") == "removed" or not is_python_test(path):
            continue
        patch = f.get("patch")
        lines = added_lines(patch) if patch is not None else None
        if lines is not None and not lines:
            continue
        errors += file_errors(path, read(path), lines)
    return errors


def _balance(text: str) -> int:
    """Open minus closed brackets outside string literals (a rough scanner)."""
    depth = 0
    quote = ""
    i = 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif text.startswith(quote, i):
                i += len(quote) - 1
                quote = ""
        elif c == "#":
            break
        elif c in "'\"":
            quote = c * 3 if text.startswith(c * 3, i) else c
            i += len(quote) - 1
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        i += 1
    return depth


def split_removal(patch: str) -> tuple[list[str], int]:
    """(removed xfail markers, other changed lines) of one file's diff.

    A removed marker is a run of removed lines that starts with an xfail marker
    (``MARK_START``) and ends where its brackets close. Blank lines do not count as changes.
    """
    lines = patch.split("\n")
    markers: list[str] = []
    other = 0
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("-") and not line.startswith("---") and MARK_START.search(line[1:]):
            block = [line[1:]]
            depth = _balance(line[1:])
            i += 1
            while depth > 0 and i < len(lines) and lines[i].startswith("-"):
                block.append(lines[i][1:])
                depth += _balance(lines[i][1:])
                i += 1
            markers.append("\n".join(block))
            continue
        changed = line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
        if changed and line[1:].strip():
            other += 1
        i += 1
    return markers, other


def removal_warnings(files: list[dict[str, Any]]) -> list[str]:
    """Warn when a removed xfail marker comes with other changes of its test file."""
    warnings: list[str] = []
    for f in files:
        path = f["filename"]
        patch = f.get("patch")
        if not is_python_test(path) or f.get("status") == "added":
            continue
        if not patch:
            warnings.append(
                f"GitHub gives no diff of {path}, so pr-rules cannot see whether it removes "
                "an xfail marker. Review the test diff by hand (ADR 120, 121)."
            )
            continue
        markers, other = split_removal(patch)
        if not markers or not other:
            continue
        ids = sorted({m.group(0) for block in markers for m in FINDING.finditer(block)})
        named = ", ".join(ids) if ids else "without a finding ID"
        warnings.append(
            f"Removing xfail {named}: {path} changes {other} lines outside the marker. "
            "The commit that removes a marker changes only the marker; an expectation of "
            "the test changes only its author (ADR 120, 121). Review the test diff."
        )
    return warnings
