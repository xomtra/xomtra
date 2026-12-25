"""The rehearsal passes on good data and says so when any part of the chain is wrong."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hacore.lake import install_extensions
from spike import rehearsal
from spike.evaluation.criteria import load
from spike.rdbms.tests.postgres import below_temporary
from spike.rehearsal import Share, rehearse, summary
from spike.synth import Shape, Tables, make
from spike.synth.api import FakeApi
from xomtra_mcp.identity import Identity

type Run = Callable[..., dict[str, Any]]
JUDGED = {
    "ingest_synthetic",
    "e_link_synthetic_precision",
    "e_link_synthetic_recall",
    "e_rec_synthetic_precision",
    "e_rec_synthetic_completeness",
}


@pytest.fixture
def run(tmp_path: Path) -> Run:
    folder = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None
    if not folder:
        install_extensions()
    return lambda count=2: rehearse(Shape(clients=60, days=21), count, tmp_path, folder)


def failed(report: dict[str, Any]) -> set[str]:
    return {n for n, ok in report["checks"].items() if not ok} | {
        n for n, found in report["thresholds"].items() if not found["passed"]
    }


def values() -> set[str]:
    """Every text of the sources: names, addresses, people. Not the words of a state."""
    made = make(Shape(clients=60, days=21))
    tables = [rows for side in ("commcell", "cmdb") for rows in made[side].values()]
    found = {v for rows in tables for row in rows for v in row.values() if isinstance(v, str)}
    return found - {"full", "incremental", "completed", "failed", "active", "retired"}


def test_good_data_pass_and_the_report_says_what_was_not_measured(run: Run) -> None:
    report = run()
    assert report["ok"], failed(report)
    assert set(report["thresholds"]) == JUDGED
    open_ones = {name for names in report["not_measured"].values() for name in names}
    assert open_ones | JUDGED == set(load().thresholds)
    # Of the CMDB only the CI that came later are new on the second night.
    second = {n: new for n, new in report["nights"][1]["new"].items() if n.startswith("cmdb.")}
    assert second == {
        "cmdb.ci": rehearsal.LATE,
        "cmdb.applications": 0,
        "cmdb.application_items": 0,
    }
    assert report["nights"][-1]["at"] == Shape(clients=60, days=21).end.isoformat()
    text = summary(report)
    written = json.dumps(report, allow_nan=False) + text
    assert len(values()) > 100
    assert not {v for v in values() if v in written}
    assert "Passed" in text
    assert "not the gate" in text


def test_jobs_that_never_arrive_are_noticed(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    whole = rehearsal.until

    def less(tables: Tables, moment: int) -> Tables:
        found = whole(tables, moment)
        return found | {"jobs": [j for j in found["jobs"] if j["client_id"] > 3]}

    monkeypatch.setattr(rehearsal, "until", less)
    report = run()
    assert "ingest_synthetic" in failed(report)
    assert "every night was stored, or failed as planned" not in failed(report)
    assert not report["ok"]


def test_a_report_that_fails_every_night(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken(FakeApi):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            self.reports["plans"].trouble.sql_error = True

    monkeypatch.setattr(rehearsal, "FakeApi", Broken)
    report = run()
    assert failed(report) >= {
        "every night was stored, or failed as planned",
        "every tool answered",
        "the state of every application is the planted one",
    }
    assert "**Failed**" in summary(report)
    assert "commvault.plans" in summary(report)
    assert not {v for v in values() if v in json.dumps(report) + summary(report)}


def test_a_wrong_link_and_a_wrong_finding_are_noticed(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def other(shape: Shape, *_: Any) -> dict[str, Tables]:
        made = make(shape)
        for row in made["truth"]["links"][:10]:
            row["ci_id"] = "CI999999"
        for row in made["truth"]["findings"][:3]:
            row["kind"] = "something else"
        return made

    monkeypatch.setattr(rehearsal, "make", other)
    assert failed(run()) >= JUDGED - {"ingest_synthetic"}


def test_a_refused_tool_is_no_success(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    def nobody(*args: Any, **more: Any) -> Identity:
        return Identity(True, subject="rehearsal", idp="dev", roles=())

    monkeypatch.setattr(rehearsal, "Identity", nobody)
    assert "every tool answered" in failed(run())


def test_nothing_to_count_is_no_success() -> None:
    judged = Share(0, 0).judged(load(), "e_rec_synthetic_precision")
    assert (judged["passed"], judged["estimate"]) == (False, None)


@pytest.mark.parametrize("count", [0, 22])
def test_impossible_nights_start_nothing(run: Run, count: int) -> None:
    with pytest.raises(ValueError, match="night"):
        run(count)


def test_nothing_outside_the_temporary_folder_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    assert below_temporary(tmp_path / "run" / "postgres") == [tmp_path / "run"]
    assert below_temporary(tmp_path) == []
    assert below_temporary(Path("/srv/elsewhere/postgres")) == []
