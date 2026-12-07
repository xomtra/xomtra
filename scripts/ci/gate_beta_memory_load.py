"""Write the state history of the replay household straight into bronze, one day per
commit, as a year of the live stream would have left it (Gate β point 3, ADR 125).

    python - <series> <days> < gate_beta_memory_load.py   (PYTHONPATH with testing/)

The same household as the replay Home Assistant (same seed and archetype), the same
rows as ``history/history_during_period`` would return (``StateRow.from_compressed``)
and the same insert (``bronze.write_states``): only the WebSocket round trips of one
hour x 50 entities (about 180,000 for a year) are left out, which take longer than the
whole job may run. Run by gate-beta-memory.sh inside the job container.
"""

import sys
import time
from datetime import UTC, datetime

from hacore import bronze, lake
from hacore.history import StateRow
from hacore.ingest import SOURCE_HISTORY
from xomtra_testing.replay_ha import ReplayHome

DAY = 86_400.0

series, days = int(sys.argv[1]), int(sys.argv[2])
home = ReplayHome(archetype="power_user", n_series=series, history_days=days)
con = lake.connect(lake.LakeSettings.from_env())
ids = sorted(home.entities)
now = time.time()
lower, written = home.t0, 0
while lower < now:
    upper = min(lower + DAY, now)
    window = {
        "start_time": datetime.fromtimestamp(lower, UTC).isoformat(),
        "end_time": datetime.fromtimestamp(upper, UTC).isoformat(),
        "entity_ids": ids,
    }
    rows = [
        StateRow.from_compressed(entity_id, s)
        for entity_id, states in home.history(window, now).items()
        for s in states
    ]
    written += bronze.write_states(con, rows, source=SOURCE_HISTORY)
    lower = upper
print(f"states written: {written} ({len(ids)} entities, {days} days)", flush=True)
