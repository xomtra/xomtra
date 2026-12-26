"""Independent negative tests: the nightly analysis and the confirmed drops (ADR 165 C)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import Any

import duckdb
import pytest
from pydantic import SecretStr

from hacore import run_history as rh
from xomtra_ingest import analysis_store, tasks
from xomtra_ingest.settings import IngestSettings

ACK = rh.Acknowledgement("correlation", rh.MAIN, 0, datetime(2026, 6, 1, tzinfo=UTC))


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The analyses that ran; the lake refuses everything about the confirmations."""
    ran: list[str] = []

    class Result:
        def as_dict(self) -> dict[str, Any]:
            return {}

    def analysis(name: str) -> Any:
        def run(*_a: Any, **_k: Any) -> Result:
            ran.append(name)
            return Result()

        return run

    @contextmanager
    def lake(*_a: Any, **_k: Any) -> Iterator[duckdb.DuckDBPyConnection]:
        con = duckdb.connect()
        try:
            yield con
        finally:
            con.close()

    monkeypatch.setattr(tasks, "open_lake", lake)
    monkeypatch.setattr(tasks.analysis_store, "with_overrides", lambda s: s)
    monkeypatch.setattr(tasks, "_dismiss", lambda con, s: None)
    monkeypatch.setattr(tasks.correlations, "count_series", lambda con, params: 100)
    monkeypatch.setattr(tasks.correlations, "drop_other_windows", lambda con, w: 0)
    monkeypatch.setattr(tasks.correlations, "run", analysis("correlations"))
    monkeypatch.setattr(tasks.anomalies, "run", analysis("anomalies"))
    return ran


@pytest.mark.xfail(strict=True, reason="N447-1: a refused confirmation stops the whole analysis")
@pytest.mark.parametrize("task", ["find_correlations", "find_anomalies"])
def test_a_confirmation_that_fails_does_not_stop_the_findings(
    monkeypatch: pytest.MonkeyPatch, ran: list[str], task: str
) -> None:
    """ "No finding depends on it": a run whose history fails still stores its findings
    (#444), so an error while applying a confirmation must not prevent them either. The
    task may fail afterwards."""

    def conflict(*_a: Any, **_k: Any) -> int:
        raise duckdb.TransactionException("conflict")

    monkeypatch.setattr(analysis_store, "load_drop_acknowledgements", lambda s: [ACK])
    monkeypatch.setattr(tasks.run_history, "apply_acknowledgements", conflict)
    with suppress(duckdb.Error):
        getattr(tasks, task)(IngestSettings())
    assert ran


def test_a_store_that_is_down_confirms_nothing_and_stops_nothing(
    monkeypatch: pytest.MonkeyPatch, ran: list[str]
) -> None:
    pytest.importorskip("psycopg2")
    given: list[list[rh.Acknowledgement]] = []

    def applied(_con: Any, acks: Any, **_k: Any) -> int:
        given.append(list(acks))
        return 0

    monkeypatch.setattr(tasks.run_history, "apply_acknowledgements", applied)
    down = IngestSettings(ops_pg_host="127.0.0.1", ops_pg_port=1, ops_pg_password=SecretStr("x"))
    tasks.find_correlations(down)
    tasks.find_anomalies(down)
    assert given == [[], []]
    assert set(ran) == {"correlations", "anomalies"}
