"""The nights in which something goes wrong (ADR 166): each ends as planned, or it is noticed."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hacore.lake import install_extensions
from spike import daily, rehearsal
from spike.common.store import Written
from spike.commvault.client import ReportApi
from spike.evaluation.criteria import load
from spike.rehearsal import OUTAGES, rehearse, summary
from spike.synth import Shape
from spike.tests.test_rehearsal import failed

type Run = Callable[..., dict[str, Any]]
STORED = "every night was stored, or failed as planned"
WHOLE = "every night brought all that the sources had then"


@pytest.fixture
def run(tmp_path: Path) -> Run:
    folder = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None
    if not folder:
        install_extensions()
    return lambda count, troubles: rehearse(
        Shape(clients=60, days=21), count, tmp_path, folder, troubles
    )


def test_the_nights_of_the_criteria_end_as_planned(run: Run) -> None:
    plan = load().nights
    troubles = {t.night: t.kind for t in plan.troubles}
    report = run(plan.count, troubles)
    assert report["ok"], failed(report)
    assert report["nights_of_the_criteria"]
    assert rehearsal.OTHER_NIGHTS not in summary(report)
    nights = dict(enumerate(report["nights"], 1))
    assert {n: night["trouble"] for n, night in nights.items() if night["trouble"]} == troubles
    for number, night in nights.items():
        assert night["failed"].keys() == OUTAGES.get(troubles.get(number, ""), set())
    # Each change came in its night and in no other.
    changes = {n: {k for k, v in night["changed"].items() if v} for n, night in nights.items()}
    of = {kind: night for night, kind in troubles.items()}
    assert {n: c for n, c in changes.items() if c} == {
        of["changed_job"]: {"commvault.jobs"},
        of["renamed_client"]: {"commvault.clients"},
    }
    # The CI that came in the night of the outage of the CMDB are there one night later.
    assert nights[of["cmdb_down"] + 1]["new"]["cmdb.ci"] == rehearsal.LATE
    assert all(f"planned trouble: `{kind}`" in summary(report) for kind in of)


@pytest.mark.parametrize("trouble", sorted(OUTAGES))
def test_an_outage_nobody_reports_is_noticed(
    run: Run, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    whole = daily.daily

    def silent(*args: Any, **more: Any) -> daily.Report:
        report = whole(*args, **more)
        report.failed.clear()
        return report

    monkeypatch.setattr(rehearsal, "daily", silent)
    assert STORED in failed(run(4, {3: trouble}))


def test_an_outage_that_was_not_planned_is_noticed(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(OUTAGES, "expired_token", {"commvault.jobs"})
    assert {STORED, WHOLE} <= failed(run(4, {3: "expired_token"}))


def test_a_part_of_a_failed_pull_is_noticed(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pull fails and yet some of its rows are stored, by whatever way."""
    whole = daily.daily

    def leaking(con: Any, work: Any, clock: Any) -> daily.Report:
        report = whole(con, work, clock)
        if "commvault.jobs" in report.failed:
            table = rehearsal.NAMES["commvault.jobs"].table("silver")
            con.execute(
                f"INSERT INTO {table} BY NAME SELECT * REPLACE (job_id + 1000000 AS job_id) "
                f"FROM {table} LIMIT 1"
            )
        return report

    monkeypatch.setattr(rehearsal, "daily", leaking)
    report = run(4, {3: "short_page"})
    assert WHOLE in failed(report)
    assert report["nights"][2]["not_whole"] == ["commvault.jobs"]


@pytest.mark.parametrize(
    ("trouble", "dataset"),
    [("late_job", "jobs"), ("changed_job", "jobs"), ("renamed_client", "clients")],
)
def test_a_change_that_never_arrives_is_noticed(
    run: Run, monkeypatch: pytest.MonkeyPatch, trouble: str, dataset: str
) -> None:
    """A connector that keeps what it knows would miss what the source corrects later."""
    known: dict[Any, Any] = {}
    calls: list[int] = []
    whole = ReportApi.pull

    def pull(self: ReportApi, wanted: Any) -> Any:
        found = whole(self, wanted)
        if wanted.name == dataset:
            calls.append(1)
            newest = max((r.get("end_utc", 0) for r in known.values()), default=-1)
            kept = [
                known.get(wanted.key_of(r), r)
                for r in found.rows
                if wanted.key_of(r) in known or r.get("end_utc", 0) >= newest or len(calls) == 1
            ]
            known.update({wanted.key_of(r): r for r in kept})
            found.rows[:] = kept
        return found

    monkeypatch.setattr(ReportApi, "pull", pull)
    assert WHOLE in failed(run(5, {4: trouble}))


def test_other_nights_than_those_of_the_criteria_are_named(run: Run) -> None:
    report = run(2, {})
    assert report["ok"]
    assert not report["nights_of_the_criteria"]
    assert rehearsal.OTHER_NIGHTS in summary(report)
    assert "Verified on synthetic data only" in summary(report)


def test_the_planned_number_of_nights_without_the_troubles_is_named(run: Run) -> None:
    assert not run(load().nights.count, {})["nights_of_the_criteria"]


def test_the_command_runs_the_nights_of_the_criteria(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def asked(shape: Shape, count: int, *more: Any, **_: Any) -> None:
        raise RuntimeError(shape, count, more[-1])

    plan = load().nights
    monkeypatch.setattr(rehearsal, "install_extensions", lambda: None)
    monkeypatch.setattr(rehearsal, "rehearse", asked)
    monkeypatch.setattr("sys.argv", ["rehearsal", "--out", str(tmp_path / "out.json")])
    with pytest.raises(RuntimeError) as called:
        rehearsal.main()
    assert called.value.args == (Shape(), plan.count, {t.night: t.kind for t in plan.troubles})


def test_a_row_that_goes_does_not_fit_and_stops_nothing() -> None:
    assert rehearsal.expected({1: {"a": 1}, 2: {"a": 2}}, {1: {"a": 1}}) == Written(1, 0, 1, 0)


def test_an_unknown_trouble_is_refused(run: Run) -> None:
    with pytest.raises(ValueError, match="unknown troubles"):
        run(4, {3: "earthquake"})
