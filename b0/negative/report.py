"""A table out of B0_RESULTS files: attempt, expected, result, and whether it counts.

python report.py RESULTS.json...
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any


def rows(records: list[dict[str, Any]]) -> list[str]:
    built: dict[str, list[dict[str, Any]]] = defaultdict(list)
    finds: dict[str, dict[str, Any]] = {}
    for record in records:
        if record["phase"] == "as built":
            built[record["attempt"]].append(record)
        else:
            finds[record["attempt"]] = record
    lines = []
    for attempt in sorted(built.keys() | finds.keys()):
        tried = built[attempt]
        bad = [record for record in tried if record["verdict"] != "denied"]
        fault = finds.get(attempt)
        found = "not run" if fault is None else "yes" if fault["verdict"] == "through" else "NO"
        outcome = f"denied {len(tried)}x" if tried else "not run"
        note = ""
        if bad:
            kinds = sorted({record["verdict"] for record in bad})
            outcome = f"**{'/'.join(kinds)} {len(bad)} of {len(tried)}**"
            note = bad[0]["detail"][:160].replace("|", "\\|")
        name = "" if fault is None else fault["phase"].removeprefix("fault ")
        lines.append(f"| {attempt} | denied | {outcome} | {found} ({name}) | {note} |")
    return lines


def main() -> None:
    records = [record for path in sys.argv[1:] for record in json.loads(Path(path).read_text())]
    print("| Attempt | Expected | Result | Finds its fault | Detail |\n|---|---|---|---|---|")
    print("\n".join(rows(records)))


if __name__ == "__main__":
    main()
