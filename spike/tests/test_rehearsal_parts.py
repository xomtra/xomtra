"""Errors planted by another session are judged apart from those of the generator (ADR 166)."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hacore.lake import install_extensions
from spike import rehearsal
from spike.rehearsal import rehearse, summary
from spike.synth import CASES, Row, Shape, Tables, make
from spike.tests.test_rehearsal import failed

type Run = Callable[[Any], dict[str, Any]]
LINKS, REC = (
    "e_link_independent_precision",
    "the reconciliation is right in the part of the other session",
)
ENOUGH = "the other session has enough cases of each kind"


@pytest.fixture
def run(tmp_path: Path) -> Run:
    folder = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None
    if not folder:
        install_extensions()
    return lambda plant: rehearse(Shape(clients=120, days=21), 2, tmp_path, folder, plant=plant)


def simple(tables: dict[str, Tables], count: int = CASES) -> list[Row]:
    """Another system in the CMDB for linked pairs in which nothing else differs."""
    truth, items = tables["truth"], {i["ci_id"]: i for i in tables["cmdb"]["items"]}
    differ = {f.get("client_id") for f in truth["findings"]}
    free = [p for p in truth["links"] if p["key"] == "fqdn" and p["client_id"] not in differ]
    cases = []
    for found in free[:count]:
        items[found["ci_id"]]["os"] = "Another system"
        ids = {"client_id": found["client_id"], "ci_id": found["ci_id"]}
        truth["findings"].append({"kind": "attribute_differs", "attribute": "os"} | ids)
        cases.append({"kind": "other_os"} | ids)
    return cases


def test_both_parts_pass_and_are_told_apart(run: Run) -> None:
    report = run(lambda tables, _: simple(tables))
    assert report["ok"], failed(report)
    assert report["thresholds"][LINKS]["total"] == CASES
    assert {s["total"] for s in report["independent"].values()} == {CASES}
    planted = len(make(Shape(clients=120, days=21))["truth"]["findings"])
    assert report["thresholds"]["e_rec_synthetic_completeness"]["total"] == planted
    assert report["not_measured"][rehearsal.ALONE] == ["e_link_synthetic_recall"]
    assert "part of the other session" in summary(report)


def test_too_few_cases_are_noticed(run: Run) -> None:
    assert failed(run(lambda tables, _: simple(tables, CASES - 1))) == {ENOUGH}


def test_nothing_planted_is_no_success(run: Run) -> None:
    assert {ENOUGH, LINKS, REC} <= failed(run(lambda *_: []))


def test_a_wrong_finding_counts_only_in_its_part(run: Run) -> None:
    def plant(tables: dict[str, Tables], _: int) -> list[Row]:
        cases = simple(tables)
        del tables["truth"]["findings"][-2:]  # what the server says there is now too much
        return cases

    # The counts of the answers are of both parts.
    assert failed(run(plant)) == {REC, "the counts of the answers are the planted ones"}


def test_a_wrong_link_of_the_other_part_is_noticed(run: Run) -> None:
    def plant(tables: dict[str, Tables], _: int) -> list[Row]:
        cases = simple(tables)
        tables["truth"]["links"].remove(
            next(p for p in tables["truth"]["links"] if p["ci_id"] == cases[0]["ci_id"])
        )
        return cases

    report = run(plant)
    assert LINKS in failed(report)
    assert report["thresholds"]["e_link_synthetic_precision"]["passed"]


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda t: t["commcell"]["clients"].pop(), "which clients or jobs"),
        (lambda t: t["commcell"]["jobs"][0].update(status="failed"), "which clients or jobs"),
        (lambda t: t["cmdb"]["items"].append(t["cmdb"]["items"][0]), "one id"),
    ],
)
def test_what_another_session_may_not_change(change: Any, why: str) -> None:
    def plant(tables: dict[str, Tables], _: int) -> list[Row]:
        change(tables)
        return []

    with pytest.raises(ValueError, match=why):
        make(Shape(), plant)
