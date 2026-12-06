"""The nightly analyses in the worker's run history (``worker.job_run``) as JSON, newest
first: status, trigger and result with the peak resident memory of the analysis process
and of each step (ADR 125 point 4). Run inside the job container by gate-beta-memory.sh.
"""

import json

from xomtra_ingest import worker
from xomtra_ingest.settings import IngestSettings

s = IngestSettings()
store = worker.PostgresRunStore(s.ops_pg_uri(s.worker_pg_db), keep_days=s.worker_runs_keep_days)
try:
    rows = store.outcomes(worker.ANALYSIS_JOB, 20)
finally:
    store.close()
print(json.dumps([{"trigger": t, "status": st, "result": r} for t, st, r in rows], default=str))
