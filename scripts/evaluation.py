#!/usr/bin/env python3
"""The check ``evaluation``: do two runs of the nightly analyses give the same results?
(ADR 134 point 2C, MOST 7.) Standard library only.

    python3 scripts/evaluation.py base.json head.json

Compares the outputs of ``scripts/evaluation_run.py`` by the criteria next to this
script: the same rows, texts, flags, ranks and counts, floating point within the
tolerance. The script and the criteria come from the base branch. A new column or a new
value of the report is a notice; a missing or changed one is a difference. An output that
is unreadable, empty or lacks a household is an error, never "the same".
"""

from __future__ import annotations

import json
import math
import os
import sys
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any

CRITERIA = Path(__file__).resolve().parent / "evaluation_criteria.toml"
MAX_BYTES = 200_000_000
SHOWN = 40
type Row = dict[str, Any]


class OutputError(ValueError):
    """An output that cannot be compared."""


def _no_constant(name: str) -> Any:
    raise OutputError(f"{name} is not a value of an output")


def load(path: Path) -> dict[str, Any]:
    if path.stat().st_size > MAX_BYTES:
        raise OutputError(f"{path.name} is larger than {MAX_BYTES} bytes")
    try:
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=_no_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as err:
        raise OutputError(f"{path.name} is not JSON: {type(err).__name__}") from err
    if not isinstance(data, dict) or not data:
        raise OutputError(f"{path.name} holds no household")
    return data


def rows_by_key(rows: Any, key: list[str], where: str) -> dict[str, Row]:
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise OutputError(f"{where} is not a list of rows")
    out: dict[str, Row] = {}
    for row in rows:
        if missing := [k for k in key if k not in row]:
            raise OutputError(f"{where}: a row lacks {missing}")
        out[json.dumps([row[k] for k in key])] = row
    if len(out) != len(rows):
        raise OutputError(f"{where}: two rows have the same key")
    return out


def same(a: Any, b: Any, tolerance: dict[str, float]) -> bool:
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y, tolerance) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k], tolerance) for k in a)
    if isinstance(a, float) and isinstance(b, float):
        # 1e999 reads as infinity, which would be close to nothing and to itself
        tiny = max(abs(a), abs(b)) < tolerance["tiny_below"]
        relative = tolerance["tiny_relative" if tiny else "relative"]
        return math.isfinite(a) and math.isfinite(b) and math.isclose(a, b, rel_tol=relative)
    return type(a) is type(b) and bool(a == b)


def _text(value: Any) -> str:
    """A value of an output for the log: one line, no control characters, short."""
    return _short(json.dumps(value))


def _short(text: str) -> str:
    return text if len(text) <= 80 else text[:77] + "..."


def compare_table(
    base: dict[str, Row], head: dict[str, Row], ignore: list[str], tolerance: dict[str, float]
) -> tuple[list[tuple[str, str]], set[str]]:
    """(differences as (kind, text), new columns) of one table of one household. The keys
    are JSON already."""
    found = [("missing row", _short(k)) for k in base if k not in head]
    found += [("new row", _short(k)) for k in head if k not in base]
    new: set[str] = set()
    for key, row in base.items():
        other = head.get(key)
        if other is None:
            continue
        new |= other.keys() - row.keys()
        for column, value in row.items():
            if column not in other:
                found.append((f"{column} missing", _short(key)))
            elif column not in ignore and not same(value, other[column], tolerance):
                found.append((column, f"{_short(key)}: {_text(value)} -> {_text(other[column])}"))
    return found, new


def too_few(output: dict[str, Any], minimum: dict[str, int], name: str) -> list[str]:
    """Errors when a run found less than the fixed set must give."""
    kinds: Counter[str] = Counter()
    for household in output.values():
        for row in household["finding"]:
            kinds.update(["finding", str(row["finding_type"])])
    return [
        f"{name}: {kinds[kind]} rows of {kind}, at least {least} expected"
        for kind, least in minimum.items()
        if kinds[kind] < least
    ]


def compare(
    base: dict[str, Any], head: dict[str, Any], criteria: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """(differences, notices). Raises OutputError when the outputs cannot be compared."""
    if base.keys() != head.keys():
        raise OutputError(f"households differ: {_text(sorted(base.keys() ^ head.keys()))}")
    lines: list[str] = []
    notices: list[str] = []
    tables = criteria["tables"]
    for name in base:
        for side, output in (("base", base), ("head", head)):
            if not isinstance(output[name], dict) or not tables.keys() <= output[name].keys():
                raise OutputError(f"{side} {_text(name)}: a result table is missing")
        for table, rule in tables.items():
            where = f"{name}.{table}"
            before = rows_by_key(base[name][table], rule["key"], f"base {where}")
            after = rows_by_key(head[name][table], rule["key"], f"head {where}")
            if not (before and after) and not rule.get("may_be_empty"):
                raise OutputError(f"{where}: no rows")
            found, new = compare_table(before, after, rule["ignore"], criteria["tolerance"])
            if table == "report":  # a new count in the report of a task is not a result
                notices += [f"{where}: new {t}" for kind, t in found if kind == "new row"]
                found = [f for f in found if f[0] != "new row"]
            notices += [f"{where}: new column {_text(c)}" for c in sorted(new)]
            lines += [f"{where}: {kind}: {text}" for kind, text in found]
    if few := [
        *too_few(base, criteria["minimum"], "base"),
        *too_few(head, criteria["minimum"], "head"),
    ]:
        raise OutputError("; ".join(few))
    return lines, notices


def main(argv: list[str]) -> int:
    criteria = tomllib.loads(CRITERIA.read_text(encoding="utf-8"))
    if argv[2:] == ["--exact"]:  # two runs of the same code on the same machine
        criteria["tolerance"] |= {"relative": 0.0, "tiny_relative": 0.0}
    elif argv[2:]:
        print("::error::evaluation: unknown arguments")
        return 2
    try:
        lines, notices = compare(load(Path(argv[0])), load(Path(argv[1])), criteria)
    except (OutputError, OSError) as err:
        print(f"::error::evaluation: the outputs cannot be compared: {err}")
        return 2
    for notice in notices[:SHOWN]:
        print(f"notice: {notice}")
    for line in lines[:SHOWN]:
        print(f"difference: {line}")
    if lines:
        text = (
            f"The nightly analyses give other results than the base branch ({len(lines)} "
            "differences). A change of the calculation needs an evaluation "
            "(docs/analysis-evaluation.md, Check of every pull request)."
        )
        print(f"::error::{text}")
    else:
        text = "The nightly analyses give the same results as the base branch."
        print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### evaluation\n\n{text}\n")
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
