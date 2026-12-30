#!/usr/bin/env python3
"""The check ``evaluation`` when the results change on purpose: does a measurement cover
every difference? (ADR 145 point 13, ADR 157 points 1 to 3.)

    python scripts/evaluation_cover.py --inputs inputs base.json head.json

Three questions, each answered with the formulas of the base branch, whose packages this
script runs with (it never imports the code of the pull request):

* ``differences`` - is every changed column, flag and value of the report one that the
  criteria name as measured or derived? What they do not name is covered by nothing.
* ``derived`` - do the derived columns of every finding of the pull request follow from its
  measured ones? They have no truth of their own, only a formula; another formula fails.
* ``books`` - do the counts, the weekly snapshot and the stored times agree with the rows?

A pass alone makes nothing green: the differences still need a measurement.
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import sys
import tomllib
from collections import Counter, defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import duckdb
import evaluation as ev

from hacore import actionability, areas
from hacore import correlations as corr
from hacore.context import Context
from hacore.usefulness import CORRELATION, Scorer, sort_key

type Row = dict[str, Any]
type Household = dict[str, list[Row]]

FINDINGS = ("finding", "finding_weekly")
KEY = ("finding_type", "window_days", "finding_id")
# Default target q of a finding type, by its value in the report of the pull request.
TARGET = {
    "correlation": "settings.correlation_max_q",
    "anomaly": "settings.anomaly_max_q",
    "change_point": "settings.anomaly_max_q",
}
NUMBERS = ("strength", "evidence", "nontriviality", "usefulness")
TEXTS = ("trivial_rule", "action_category", "rules_version", "ranking_version")
LAST_PLACE = 1.01e-4  # stored with four decimals; another processor may round the last one


def _key(row: Row) -> tuple[Any, ...]:
    return tuple(row[k] for k in KEY)


def _report(household: Household) -> dict[str, Any]:
    return {row["path"]: row["value"] for row in household["report"]}


def _uncovered_row(
    table: str, row: Row, known_flags: set[str], paths: re.Pattern[str]
) -> list[str]:
    """What nothing covers in a row that one side lacks."""
    if table in FINDINGS:
        return [f"flag {f}" for f in sorted(set(row["flags"]) - known_flags)]
    if table == "report" and paths.fullmatch(row["path"]):
        return []
    return ["a row on one side only"]


def _covered_columns(table: str, row: Row, cover: Mapping[str, Any], paths: re.Pattern[str]) -> Any:
    if table in FINDINGS:
        event = cover["measured_of_events"] if row["finding_type"] != CORRELATION else []
        # ``books`` compares the time of the first detection with the runs before
        return {*cover["measured"], *cover["derived"], *event, "first_detected_at"}
    if table == "analysis_run":
        return {"findings"}
    return {"value"} if table == "report" and paths.fullmatch(row["path"]) else set()


def differences(base: Household, head: Household, criteria: Mapping[str, Any]) -> list[str]:
    """Differences that nothing covers."""
    cover = criteria["cover"]
    out = [f"table {t} on one side only" for t in sorted(base.keys() ^ head.keys())]
    flags = {*cover["measured_flags"], *cover["derived_flags"]}
    # a finding on one side only is a measured difference, with any flag the base knows
    known_flags = flags | {f for row in base["finding"] for f in row["flags"]}
    paths = re.compile(rf"(?:(?:week|hour)_before\.)?(?:{'|'.join(cover['report'])})")
    for table, rule in criteria["tables"].items():
        columns = [{c for row in side[table] for c in row} for side in (base, head)]
        if all(columns):  # an empty table has none
            alone = sorted(columns[0] ^ columns[1])
            out += [f"{table}: column {c} on one side only" for c in alone]
        if table == "known":
            continue  # it follows from the runs before; ``books`` compares it
        before = ev.rows_by_key(base[table], rule["key"], f"base {table}")
        after = ev.rows_by_key(head[table], rule["key"], f"head {table}")
        for key in sorted(before.keys() | after.keys()):
            a, b = before.get(key), after.get(key)
            if a is None or b is None:
                found = _uncovered_row(table, a or b or {}, known_flags, paths)
            else:
                covered = _covered_columns(table, a, cover, paths)
                changed = {
                    c
                    for c in a
                    if c not in b
                    or (c not in rule["ignore"] and not ev.same(a[c], b[c], criteria["tolerance"]))
                }
                found = sorted(c for c in changed if c not in covered or c not in b)
                if "trivial_rule" in changed and "T6" in (a["trivial_rule"], b.get("trivial_rule")):
                    found.append("trivial_rule T6, which cannot be computed again")
                if table in FINDINGS and "flags" in found and "flags" in b:
                    other = set(a["flags"]) ^ set(b["flags"])
                    found.remove("flags")
                    found += [f"flag {f}" for f in sorted(other - flags)]
                    found += [] if other else ["order of the flags"]
            out += [f"{table} {key}: {text}" for text in found]
    return out


def public_data(base: Household, head: Household) -> list[str]:
    """Another default of the correlations or another method: ADR 145 point 16 asks for
    public data too. Refused while their limits do not count for every window."""
    before, after = _report(base), _report(head)
    values = {
        p: (before.get(p, "(none)"), after.get(p, "(none)"))  # None is a value
        for p in {**before, **after}
        if p.startswith("settings.correlation")
    }
    out = [f"{p}: {old} -> {new}" for p, (old, new) in values.items() if old != new]
    methods: list[dict[int, set[str]]] = [defaultdict(set), defaultdict(set)]
    for side, found in zip((base, head), methods, strict=True):
        for r in side["finding"]:
            if r["finding_type"] == CORRELATION:
                found[r["window_days"]].add(str(r["method"]))
    anywhere = {m for found in methods[0].values() for m in found}
    for window, used in sorted(methods[1].items()):
        # a window that found nothing before has no method of its own to compare with
        if new := used - methods[0].get(window, anywhere):
            out.append(f"method {', '.join(sorted(new))} of the {window} days")
    return out


def facts(path: Path) -> tuple[Scorer, Context]:
    """What the formulas know about the entities of a household, read by the base branch."""
    con = duckdb.connect()
    try:
        con.execute(f"ATTACH '{path}' AS lake (READ_ONLY)")
        con.execute("SET enable_external_access = false")  # the file is data, nothing more
        return actionability.load_scorer(con, "lake"), areas.load_context(con, "lake")
    finally:
        con.close()


def derived(
    household: Household, scorer: Scorer, context: Context, criteria: Mapping[str, Any]
) -> list[str]:
    """Derived columns that do not follow from the measured ones."""
    report, out = _report(household), []
    again = set(criteria["cover"]["derived_flags"])
    groups: dict[tuple[str, int], list[tuple[int, tuple[Any, ...]]]] = defaultdict(list)
    for row in household["finding"]:
        kind, where = row["finding_type"], f"finding {_key(row)}"
        flags = [f for f in row["flags"] if f not in again]
        if kind == CORRELATION:
            flags = context.explain(
                row["entity_id"], row["related_entity_id"], flags, row["explained_by"] or []
            )
        f = {
            k: row[k] for k in ("entity_id", "related_entity_id", "score", "q_value", "lag_hours")
        } | {"flags": flags}
        # T6 needs the missing hours, which no finding stores: taken as the row says.
        overlap = 1.0 if row["trivial_rule"] == "T6" else None
        scorer.score(f, kind, float(report[TARGET[kind]]), overlap)
        out += [f"{where}: {c}" for c in TEXTS if f[c] != row[c]]
        out += [
            f"{where}: {c}"
            for c in NUMBERS
            if not isinstance(row[c], float) or not abs(f[c] - row[c]) < LAST_PLACE
        ]
        if sorted(f["flags"]) != sorted(row["flags"]):
            out.append(f"{where}: flags")
        if row["hidden"] is not bool(row["flags"]):
            out.append(f"{where}: hidden")
        # the order by the stored values: what is wrong with them is reported above
        stored = {**f, **{c: row[c] for c in NUMBERS}, "flags": row["flags"]}
        tier = corr._tier(stored) if kind == CORRELATION else bool(row["flags"])
        groups[kind, row["window_days"]].append((row["rank"], (tier, *sort_key(stored))))
    for group, ranked in groups.items():
        ranked.sort(key=lambda x: x[0])
        if [rank for rank, _ in ranked] != list(range(1, len(ranked) + 1)):
            out.append(f"rank of {group}: not 1 to {len(ranked)}")
        out += [
            f"rank of {group}: {a[0]} before {b[0]}"
            for a, b in itertools.pairwise(ranked)
            if a[1] > b[1]
        ]
    return out


def books(household: Household) -> list[str]:
    """Counts, snapshot and times that do not agree with the stored rows."""
    report, rows, out = _report(household), household["finding"], []
    by_window = Counter((r["finding_type"], r["window_days"]) for r in rows)
    kinds = Counter(r["finding_type"] for r in rows)

    def expect(what: str, value: Any, wanted: Any) -> None:
        if value != wanted:
            out.append(f"{what}: {value} instead of {wanted}")

    for run in household["analysis_run"]:
        group = (run["finding_type"], run["window_days"])
        # the record of another part says only that it ran, without a count (ADR 135)
        wanted_count = by_window[group] if run["finding_type"] == CORRELATION else None
        expect(f"analysis_run {group}: findings", run["findings"], wanted_count)
    windows = [k for k in report if re.fullmatch(r"correlations\.\d+\.window_days", k)]
    for path in windows:
        task = path.removesuffix(".window_days")
        found = by_window[CORRELATION, report[path]]
        expect(f"{task}.findings", report.get(f"{task}.findings"), found)
        for name in ("p_histogram", "q_histogram"):
            bins = [v for k, v in report.items() if k.startswith(f"{task}.significance.{name}.")]
            expect(f"{task} {name}: sum", sum(bins), report.get(f"{task}.pairs_tested"))
    expect("anomalies.anomalies", report.get("anomalies.anomalies"), kinds["anomaly"])
    expect("anomalies.change_points", report.get("anomalies.change_points"), kinds["change_point"])
    expect("snapshot.findings", report.get("snapshot.findings"), len(rows))
    prefix = "snapshot.by_type."
    counted = {k.removeprefix(prefix): v for k, v in report.items() if k.startswith(prefix)}
    expect("snapshot.by_type", counted, dict(kinds))

    now = max(r["detected_at"] for r in rows)
    known = {_key(r): r["first_detected_at"] for r in household["known"]}
    for row in rows:
        if row["detected_at"] != now:
            out.append(f"finding {_key(row)}: left from an earlier run")
        if row["first_detected_at"] != known.get(_key(row), now):
            out.append(f"finding {_key(row)}: first_detected_at")
    week = max(r["week_start"] for r in household["finding_weekly"])
    snapshot = {
        _key(r): {k: v for k, v in r.items() if k not in ("week_start", "snapshot_at")}
        for r in household["finding_weekly"]
        if r["week_start"] == week
    }
    if snapshot != {_key(r): r for r in rows}:
        out.append("finding_weekly: the snapshot is not the stored findings")
    return out


def check(
    base: dict[str, Household], head: dict[str, Household], inputs: Path, criteria: dict[str, Any]
) -> list[str]:
    if base.keys() != head.keys():
        raise ev.OutputError("the outputs hold different households")
    measure, out = criteria["measure"], []
    unmeasured = set(measure["windows"]) - set(measure["public"]["windows"])
    for name, own_rows in base.items():
        known = facts(inputs / f"{name}.duckdb")
        # an error of this script, not of the pull request, when the base fails its own test
        if own := [*derived(own_rows, *known, criteria), *books(own_rows)]:
            raise ev.OutputError(f"{name}: the base branch does not follow itself: {own[0]}")
        lines = [
            *(f"covered by nothing: {t}" for t in differences(own_rows, head[name], criteria)),
            *(f"needs public data: {t}" for t in public_data(own_rows, head[name]) if unmeasured),
            *(f"another formula: {t}" for t in derived(head[name], *known, criteria)),
            *(f"does not add up: {t}" for t in books(head[name])),
        ]
        out += [f"{name}: {line}" for line in lines]
    return out


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("base", type=Path)
    parser.add_argument("head", type=Path)
    args = parser.parse_args(argv)
    criteria = tomllib.loads(ev.CRITERIA.read_text(encoding="utf-8"))
    try:
        lines = check(ev.load(args.base), ev.load(args.head), args.inputs, criteria)
    except (ev.OutputError, OSError, KeyError, TypeError, ValueError) as err:
        print(f"::error::evaluation: the outputs cannot be judged: {json.dumps(str(err))}")
        return 2
    for line in lines[: ev.SHOWN]:
        print(json.dumps(line)[1:-1])
    if lines:
        print(f"::error::evaluation: no measurement covers {len(lines)} differences")
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
