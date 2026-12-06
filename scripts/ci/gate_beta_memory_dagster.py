"""Launch a Dagster job through the daemon's queue, as its schedule does, and wait for it.

    docker compose exec -T dagster-daemon python - <job> < gate_beta_memory_dagster.py

Exits 0 when the run succeeded. Used by gate-beta-memory.sh (ADR 125 point 6).
"""

import subprocess
import sys
import time

from dagster import DagsterInstance, DagsterRunStatus, RunsFilter

TIMEOUT_S = 4 * 3600
DONE = {DagsterRunStatus.SUCCESS, DagsterRunStatus.FAILURE, DagsterRunStatus.CANCELED}

job = sys.argv[1]
instance = DagsterInstance.get()
before = {r.dagster_run.run_id for r in instance.get_run_records(filters=RunsFilter(job_name=job))}
LAUNCH = ["dagster", "job", "launch", "-w", "/app/dagster/workspace.yaml", "-j", job]
subprocess.run(LAUNCH, check=True)  # noqa: S603 - fixed command on the image's PATH
deadline = time.monotonic() + TIMEOUT_S
while time.monotonic() < deadline:
    runs = [
        r.dagster_run
        for r in instance.get_run_records(filters=RunsFilter(job_name=job), limit=5)
        if r.dagster_run.run_id not in before
    ]
    if runs and runs[0].status in DONE:
        print(f"{job} {runs[0].run_id} {runs[0].status.value}", flush=True)
        sys.exit(0 if runs[0].status == DagsterRunStatus.SUCCESS else 1)
    time.sleep(5)
print(f"{job}: no finished run within {TIMEOUT_S} s", flush=True)
sys.exit(1)
