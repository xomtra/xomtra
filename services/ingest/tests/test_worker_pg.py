"""The run store of the worker on Postgres: the history of the nightly analysis.

Needs ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), like the migration tests; the
schema comes from the migrations of the component ``ops`` (ADR 101).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import analysis_window
from hacore import migrations as mig
from xomtra_ingest import worker

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)"),
]
OPS = "worker_test_ops"


@pytest.fixture
def store() -> Iterator[worker.PostgresRunStore]:
    psycopg2 = pytest.importorskip("psycopg2")
    from psycopg2.extensions import make_dsn

    assert DSN
    name = f"wrk_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (OPS,))
        if not cur.fetchone():
            cur.execute(f"CREATE ROLE {OPS}")
        cur.execute(f"CREATE DATABASE {name}")
        cur.execute(f"GRANT CREATE ON DATABASE {name} TO {OPS}")
    params = mig.Params({"ops_user": OPS}, {})
    with closing(psycopg2.connect(DSN, dbname=name)) as conn:
        mig.migrate(conn, mig.load("ops"), params, lambda n: f'"{n}"', version="test")
    s = worker.PostgresRunStore(make_dsn(DSN, dbname=name))
    try:
        yield s
    finally:
        s.close()
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def _night(days: int, peak: int | None) -> dict[str, Any]:
    window = {"window_days": days, "mode": "auto", "budget_mib": 1024, "series": 80}
    return {"correlations": [{"window": window}, {"window": window}], "peak_rss_mib": peak}


def test_outcomes_newest_first_without_running_or_other_jobs(
    store: worker.PostgresRunStore,
) -> None:
    oom = {"peak_rss_mib": 990, "out_of_memory": True}
    store.finish(store.start("catalog_daily", "schedule"), "success", None, _night(180, 700))
    store.finish(store.start("catalog_daily", "schedule"), "failure", "MemoryError", oom)
    store.finish(store.start("catalog_daily", worker.RETRY_TRIGGER), "failure", "x", oom)
    store.finish(store.start("ingest_hourly", "schedule"), "success", None, {"n": 1})
    store.start("catalog_daily", "manual")  # still running
    out = store.outcomes("catalog_daily", 30)
    assert [(t, st) for t, st, _r in out] == [
        (worker.RETRY_TRIGGER, "failure"),
        ("schedule", "failure"),
        ("schedule", "success"),
    ]
    # jsonb comes back as Python objects that the worker reads as history
    assert out[0][2] == oom
    assert worker.failed_nights(out) == 1
    history = worker.past_runs(r for _t, st, r in out if st == "success")
    assert history == (analysis_window.PastRun(180, "auto", 1024, 700),)
    assert len(store.outcomes("catalog_daily", 1)) == 1


def test_scheduler_reads_its_own_records_back(store: worker.PostgresRunStore) -> None:
    """The real result of a night, written as jsonb by the worker, is next night's
    history; a NULL result (a child that could not start) ends nothing."""
    store.finish(store.start("catalog_daily", "schedule"), "success", None, _night(120, 950))
    store.finish(store.start("catalog_daily", "schedule"), "failure", "spawn", None)
    out = store.outcomes("catalog_daily", 30)
    assert out[0][2] is None
    history = worker.past_runs(r for _t, st, r in out if st == "success")
    cap, why = analysis_window.guard(history, 1024)
    assert cap == 90
    assert "90 %" in why
