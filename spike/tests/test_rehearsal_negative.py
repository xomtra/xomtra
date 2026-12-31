"""The rehearsal must not pass with a broken connector, nor tell a secret or a value.

Written by another session than the rehearsal (ADR 104)."""

import dataclasses
import json
import logging
import re
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from spike import rehearsal
from spike.common.contract import Dataset
from spike.common.source import Pull, SourceError
from spike.commvault.client import ReportApi
from spike.rdbms.client import Database
from spike.rdbms.tests.postgres import PASSWORD
from spike.server.data import Sources
from spike.synth import Row, Shape
from spike.synth.api import FakeApi, Trouble
from spike.tests.test_rehearsal import Run, failed, run, values

__all__ = ["run"]
WORKFLOW = Path(__file__).parents[2] / ".github/workflows/spike.yml"
STATES = "the state of every application is the planted one"
STREAKS = "the planted streaks of failures were found"
NIGHTS = "every night was stored, or failed as planned"
ROWS = "every row of the lake is the one of its source"


def spoil(monkeypatch: pytest.MonkeyPatch, name: str, change: Callable[[Row], Row | None]) -> None:
    """The connector gives other rows of one dataset; ``None`` leaves a row out."""

    def wrap(original: Callable[[Any, Dataset], Pull]) -> Callable[[Any, Dataset], Pull]:
        def pull(self: Any, dataset: Dataset) -> Pull:
            found = original(self, dataset)
            if dataset.name != name:
                return found
            changed = [change(dict(row)) for row in found.rows]
            return dataclasses.replace(found, rows=[r for r in changed if r is not None])

        return pull

    for connector in (ReportApi, Database):
        monkeypatch.setattr(connector, "pull", wrap(connector.pull))


@pytest.mark.parametrize(
    ("dataset", "change", "noticed"),
    [
        ("jobs", lambda r: None, {"ingest_synthetic", STATES}),
        ("jobs", lambda r: r | {"status": "completed"}, {STREAKS}),
        ("jobs", lambda r: r | {"client_id": r["client_id"] + 1}, {"ingest_synthetic"}),
        ("jobs", lambda r: r | {"start_utc": r["start_utc"] - 86400}, {"ingest_synthetic"}),
        ("jobs", lambda r: r | {"read_bytes": 1}, {"ingest_synthetic"}),
        ("plans", lambda r: r | {"rpo_hours": 100_000}, {STATES}),
        ("clients", lambda r: r | {"host_name": "x", "ip": "x"}, {"e_link_synthetic_recall"}),
        ("ci", lambda r: None, {"e_link_synthetic_precision", "e_rec_synthetic_completeness"}),
        ("ci", lambda r: r | {"owner": "x"}, {"e_rec_synthetic_precision"}),
        ("ci", lambda r: r | {"ip": f"{r['ip']}/32"}, {ROWS}),
        ("ci", lambda r: r | {"backup_required": False}, {"e_rec_synthetic_completeness", STATES}),
        ("applications", lambda r: None, {STATES}),
        ("applications", lambda r: r | {"status": "retired"}, {STATES}),
        ("application_items", lambda r: None, {STATES}),
    ],
)
def test_a_connector_that_changes_the_data_is_noticed(
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    dataset: str,
    change: Callable[[Row], Row | None],
    noticed: set[str],
) -> None:
    spoil(monkeypatch, dataset, change)
    report = run()
    assert failed(report) >= noticed
    assert not report["ok"]


def test_a_lost_job_that_read_nothing_is_counted(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    """The volume of its day stays the same, only the number of jobs shows it."""
    spoil(monkeypatch, "jobs", lambda r: r if r.get("read_bytes") else None)
    found = run()["thresholds"]["ingest_synthetic"]
    assert found["right"] < found["total"]


def test_a_threshold_that_is_missed_fails_the_run_alone(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All rows are there and the numbers fit, but the findings are about other servers."""
    original = Sources.get_reconciliation

    def wrong(*args: Any, **more: Any) -> dict[str, Any]:
        told = original(*args, **more)
        moved = [f | {"ci_id": f"other-{n}"} for n, f in enumerate(told["findings"])]
        return told | {"findings": moved}

    monkeypatch.setattr(Sources, "get_reconciliation", wrong)
    report = run()
    assert failed(report) == {"e_rec_synthetic_precision", "e_rec_synthetic_completeness"}
    assert not report["ok"]


def test_one_night_that_fails_is_not_made_good_by_the_next(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    original, nights = ReportApi.pull, []

    def pull(self: ReportApi, dataset: Dataset) -> Pull:
        if dataset.name == "plans":
            nights.append(dataset)
            if len(nights) == 1:
                raise SourceError("plans: not tonight")
        return original(self, dataset)

    monkeypatch.setattr(ReportApi, "pull", pull)
    report = run()
    assert [bool(night["failed"]) for night in report["nights"]] == [True, False]
    assert failed(report) == {NIGHTS, "every night brought all that the sources had then"}
    assert not report["ok"]


@pytest.mark.parametrize(
    "trouble",
    [
        Trouble(sql_error=True),
        Trouble(extra_column=True),
        Trouble(wrong_type=True),
        Trouble(ignore_limit=True),
        Trouble(padding=100_000),
    ],
)
def test_no_secret_and_no_value_is_told(
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trouble: Trouble,
) -> None:
    """The report, the summary and the log of the job are public."""

    class Troubled(FakeApi):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            for name in ("plans", "storage"):
                self.reports[name].trouble = dataclasses.replace(trouble)

    monkeypatch.setattr(rehearsal, "FakeApi", Troubled)
    caplog.set_level(logging.DEBUG)
    report = run()
    told = json.dumps(report) + rehearsal.summary(report) + caplog.text
    secrets = {PASSWORD, rehearsal.TOKEN, "a value nobody asked for", "not a number"}
    assert not {v for v in values() | secrets if v in told}


def test_the_password_is_in_no_argument_and_its_file_is_private(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    original, files = subprocess.run, []

    def watched(command: list[str], **more: Any) -> Any:
        assert PASSWORD not in " ".join(command)
        assert PASSWORD not in str(more.get("env"))
        if "--pwfile" in command:
            file = Path(command[command.index("--pwfile") + 1])
            files.append((file.read_text(), stat.S_IMODE(file.stat().st_mode)))
        return original(command, **more)

    monkeypatch.setattr(subprocess, "run", watched)
    run()
    assert files == [(PASSWORD, 0o600)]
    assert re.fullmatch(r"[0-9a-f]{32}", PASSWORD)


def test_the_environment_leads_to_no_other_source_and_no_other_lake(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    other = tmp_path_factory.mktemp("other")
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "")
    for name, value in {
        "PGPORT": "1",
        "PGUSER": "somebody",
        "PGDATABASE": "elsewhere",
        "PGDATA": str(other / "pg"),
        "XOMTRA_LAKE_DATA_PATH": str(other / "lake"),
        "XOMTRA_LAKE_PG_HOST": "192.0.2.1",
    }.items():
        monkeypatch.setenv(name, value)
    report = run()
    assert report["ok"], failed(report)
    assert list(other.iterdir()) == []


@pytest.mark.parametrize("ok", [True, False])
def test_the_exit_code_and_the_files_say_the_same(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory, ok: bool
) -> None:
    report = run() | {"ok": ok}
    folder = tmp_path_factory.mktemp("out")
    out, text = folder / "report.json", folder / "summary.md"
    text.write_text("of another step\n")
    monkeypatch.setattr(rehearsal, "install_extensions", lambda: None)
    monkeypatch.setattr(rehearsal, "rehearse", lambda *_, **__: report)
    monkeypatch.setattr("sys.argv", ["rehearsal", "--out", str(out), "--summary", str(text)])
    assert rehearsal.main() == (0 if ok else 1)
    assert json.loads(out.read_text())["ok"] is ok
    assert text.read_text().startswith("of another step\n")
    assert ("**Failed**" in text.read_text()) is not ok


@pytest.mark.parametrize(("clients", "days"), [(0, 35), (1, 35), (39, 35), (200, 0), (200, 20)])
def test_a_shape_without_room_for_the_faults_is_refused(clients: int, days: int) -> None:
    with pytest.raises(ValueError, match="at least"):
        Shape(clients=clients, days=days)


def test_the_workflow_has_no_way_to_more_rights() -> None:
    """The repository is public: a pull request of anybody runs this."""
    text = WORKFLOW.read_text(encoding="utf-8")
    flow = yaml.safe_load(text)
    events = flow[True]  # YAML reads the word "on" as a truth value
    assert set(events) == {"pull_request", "push"}
    assert set(events["pull_request"]) == {"paths"}
    assert events["push"]["branches"] == ["main"]
    assert flow["permissions"] == {}
    used = set(re.findall(r"\$\{\{\s*(.*?)\s*\}\}", text))
    parts = {"matrix.part", "strategy.job-index", "strategy.job-total"}  # numbers, see below
    assert used == {"github.ref", "github.event_name == 'pull_request'"} | parts
    for name, job in flow["jobs"].items():
        assert job["permissions"] == {"contents": "read"}, name
        assert job["timeout-minutes"] <= 15
        assert not {"env", "environment", "secrets", "continue-on-error", "if"} & set(job)
        matrix = job.get("strategy", {}).get("matrix", {"part": [1]})
        assert set(matrix) == {"part"}
        assert all(type(part) is int for part in matrix["part"])
        for step in job["steps"]:
            assert "continue-on-error" not in step
            assert "||" not in step.get("run", "")
            if "uses" in step:
                assert re.fullmatch(r"[\w/-]+@[0-9a-f]{40}", step["uses"])
            if "checkout" in step.get("uses", ""):
                assert step["with"] == {"persist-credentials": False}


def test_the_artifact_is_the_report_and_nothing_else() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["rehearsal"]["steps"]
    kept = [s["with"] for s in steps if "upload-artifact" in s.get("uses", "")]
    assert [(k["path"], k["if-no-files-found"]) for k in kept] == [("rehearsal.json", "error")]
