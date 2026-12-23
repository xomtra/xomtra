"""Did the last correction slow the first query down? Two stands on one machine, the old and
the new code, measured in turns, so a slow machine slows both.

    ab_first.py NAME=CODE_DIR=WORK_DIR ...      every value is printed, none is left out"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys

QUERIES = ("1 last good backup", "2 failed in 30 days", "5 jobs per day")
ROUNDS = 6

times: dict[str, list[float]] = {}
sides = [a.split("=") for a in sys.argv[1:]]
for i in range(ROUNDS):
    for query in QUERIES:
        for name, code, work in sides if i % 2 else reversed(sides):
            env = {**os.environ, "B0_WORK": work, "PYTHONPATH": code}
            out = subprocess.run([sys.executable, f"{code}/k34_speed.py", query], env=env, capture_output=True, text=True, check=True)
            times.setdefault(name, []).append(round(float(out.stdout), 2))
for name, all_of_it in times.items():
    print(json.dumps({"name": "first query", "side": name, "median": statistics.median(all_of_it), "slowest": max(all_of_it),
                      "over_ten_seconds": sum(t > 10 for t in all_of_it), "times": all_of_it}))
