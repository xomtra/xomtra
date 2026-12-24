"""What a rehearsal once let pass: rows that differ, late nights, answers read only in part.

Written by another session than the rehearsal (ADR 104)."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from spike import rehearsal
from spike.commvault.client import ReportApi
from spike.rdbms.client import Database
from spike.server.data import Sources
from spike.synth import Shape, make
from spike.synth.api import FakeApi
from spike.tests.test_rehearsal import Run, failed, run
from spike.tests.test_rehearsal_negative import WORKFLOW, spoil

__all__ = ["run"]
type Patch = pytest.MonkeyPatch


# The thresholds let 2 % of the rows go; no other check may.
@pytest.mark.parametrize(
    ("dataset", "change"),
    [
        ("storage", lambda r: None),
        ("storage", lambda r: r | {"free_bytes": 0}),
        ("plans", lambda r: r | {"retention_days": 0, "name": "x"}),
        ("clients", lambda r: r | {"plan_id": 1}),
        ("clients", lambda r: r | {"display_name": "x"}),
        ("jobs", lambda r: r | {"written_bytes": 0}),
        ("jobs", lambda r: r | {"level": "full"}),
        ("jobs", lambda r: r | {"plan_id": 1}),
        ("jobs", lambda r: {k: v for k, v in r.items() if k != "failure_code"}),
        ("applications", lambda r: r | {"name": "x", "owner": "y"}),
    ],
)
def test_a_changed_column_is_noticed(
    run: Run, monkeypatch: Patch, dataset: str, change: Any
) -> None:
    spoil(monkeypatch, dataset, change)
    assert not run()["ok"]


def test_an_empty_cmdb_does_not_hide_behind_the_jobs(run: Run, monkeypatch: Patch) -> None:
    spoil(monkeypatch, "ci", lambda r: None)
    report = run()
    assert "the ingest agrees for each source alone" in failed(report)
    assert report["ingest_by_source"]["commvault"]["passed"]
    assert not report["ingest_by_source"]["cmdb"]["passed"]


def test_a_few_lost_jobs_are_noticed(run: Run, monkeypatch: Patch) -> None:
    spoil(monkeypatch, "jobs", lambda r: r if r["job_id"] % 70 else None)
    report = run()
    assert not report["ok"]
    assert report["differing_rows"]["commvault.jobs"] > 0
    assert "commvault.jobs: " in rehearsal.summary(report)


@pytest.mark.parametrize("dataset", ["jobs", "clients", "ci"])
def test_what_comes_only_in_the_last_night_is_noticed(
    run: Run, monkeypatch: Patch, dataset: str
) -> None:
    calls: list[int] = []
    for connector in (ReportApi, Database):

        def pull(self: Any, d: Any, original: Any = connector.pull) -> Any:
            found = original(self, d)
            if d.name == dataset:
                calls.append(1)
                if len(calls) < 3:
                    del found.rows[1:]
            return found

        monkeypatch.setattr(connector, "pull", pull)
    assert not run(3)["ok"]


def test_ci_that_never_come_are_noticed(run: Run, monkeypatch: Patch) -> None:
    first: list[Any] = []

    def pull(self: Any, d: Any, original: Any = Database.pull) -> Any:
        found = original(self, d)
        if d.name == "ci":
            first.append([dict(r) for r in found.rows])
            found.rows[:] = first[0]
        return found

    monkeypatch.setattr(Database, "pull", pull)
    report = run()
    assert not report["ok"]
    assert [n["not_whole"] for n in report["nights"]] == [[], ["cmdb.ci"]]


@pytest.mark.parametrize(
    ("tool", "change"),
    [
        (
            "describe_source",
            lambda a: a | {"datasets": [d | {"rows": 0, "last_pull": None} for d in a["datasets"]]},
        ),
        ("describe_source", lambda a: a | {"datasets": a["datasets"][:1]}),
        ("get_reconciliation", lambda a: a | {"findings": a["findings"] * 2}),
        ("get_reconciliation", lambda a: a | {"counts": {}}),
        ("get_application_backup", lambda a: a | {"counts": {}}),
        ("get_application_backup", lambda a: a | {"applications": a["applications"] * 2}),
        ("get_application_backup", lambda a: a | {"as_of": "1970-01-01T00:00:00+00:00"}),
        ("get_application_backup", lambda a: a | {"last_pulls": {}}),
        ("get_reconciliation", lambda a: a | {"findings": a["findings"] * 2, "counts": {}}),
        (
            "get_application_backup",
            lambda a: (
                a
                | {
                    "applications": [x | {"state": "valid"} for x in a["applications"]]
                    + a["applications"],
                    "as_of": "1970-01-01T00:00:00+00:00",
                    "last_pulls": {},
                }
            ),
        ),
    ],
)
def test_a_wrong_answer_is_noticed(run: Run, monkeypatch: Patch, tool: str, change: Any) -> None:
    original = getattr(Sources, tool)
    monkeypatch.setattr(Sources, tool, lambda *a, **k: change(original(*a, **k)))
    assert not run()["ok"]


# PostgreSQL allows an address of a host with the mask of its network.
def test_an_address_with_the_mask_of_its_network_is_linked(run: Run, monkeypatch: Patch) -> None:
    def masked(shape: Shape, *_: Any) -> Any:
        made = make(shape)
        for item in made["cmdb"]["items"]:
            item["ip"] += "/24"
        return made

    monkeypatch.setattr(rehearsal, "make", masked)
    report = run()
    assert not {"e_link_synthetic_recall", "e_rec_synthetic_precision"} & failed(report)


def test_a_crash_leaves_no_report_of_another_run(tmp_path: Path, monkeypatch: Patch) -> None:
    out = tmp_path / "rehearsal.json"
    out.write_text('{"ok": true}')

    def crash(*_: Any, **__: Any) -> None:
        raise RuntimeError

    monkeypatch.setattr(rehearsal, "install_extensions", lambda: None)
    monkeypatch.setattr(rehearsal, "rehearse", crash)
    monkeypatch.setattr("sys.argv", ["rehearsal", "--out", str(out)])
    with pytest.raises(RuntimeError):
        rehearsal.main()
    assert not out.exists() or not json.loads(out.read_text())["ok"]


def test_a_dataset_that_never_came_still_gives_a_report(run: Run, monkeypatch: Patch) -> None:
    class Broken(FakeApi):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            self.reports["jobs"].trouble.sql_error = True

    monkeypatch.setattr(rehearsal, "FakeApi", Broken)
    report = run()
    assert not report["ok"]
    assert "commvault.jobs" in report["nights"][0]["failed"]


@pytest.mark.parametrize("event", ["pull_request", "push"])
@pytest.mark.parametrize(
    "needed", ["docs/evaluation/llm-answers-criteria.yaml", "services/mcp-server/"]
)
def test_what_the_rehearsal_depends_on_starts_it(event: str, needed: str) -> None:
    paths = yaml.safe_load(WORKFLOW.read_text())[True][event]["paths"]
    assert any(p.startswith(needed) for p in paths)


def test_the_environment_leads_the_administrator_nowhere_else(run: Run, monkeypatch: Patch) -> None:
    monkeypatch.setenv("PGHOSTADDR", "127.0.0.9")
    monkeypatch.setenv("PGOPTIONS", "-c default_transaction_read_only=on")
    assert run()["ok"]
