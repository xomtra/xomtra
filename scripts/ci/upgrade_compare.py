"""Compares the snapshots before and after an upgrade (ADR 101); exit 1 on a loss.

python3 scripts/ci/upgrade_compare.py before.json after.json <expected lake version>
"""

import json
import sys
from pathlib import Path

before = json.loads(Path(sys.argv[1]).read_text())
after = json.loads(Path(sys.argv[2]).read_text())
lake_version = int(sys.argv[3])
problems = []
for table, n in before["rows"].items():
    m = after["rows"].get(table, -1)
    print(f"{table:24} {n:>8} -> {m:>8}")
    if n > 0 and m < n:
        problems.append(f"{table}: {n} rows before, {m} after")
lost = sorted(set(before["finding_ids"]) - set(after["finding_ids"]))
print(f"finding_id: {len(before['finding_ids'])} before, {len(after['finding_ids'])} after")
if lost:
    problems.append(f"findings lost: {lost[:5]}")
if after["lake_version"] != lake_version:
    problems.append(f"lake schema version {after['lake_version']}, expected {lake_version}")
if "upgrade-sentinel" not in before["finding_ids"]:
    problems.append("the sentinel finding was not written before the upgrade")
if before["rows"].get("bronze.ha_states", 0) <= 0:
    problems.append("the previous version wrote no states: the test proves nothing")
for p in problems:
    print("::error::" + p)
sys.exit(1 if problems else 0)
