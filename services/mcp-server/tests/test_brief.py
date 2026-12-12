"""get_brief, the spoken briefing of ADR 126 point H."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

from xomtra_mcp.brief import MAX_SENTENCES, compose
from xomtra_mcp.data import DataAccess
from xomtra_mcp.policy import Access

from .test_data_tools import ADMIN, READER, call, server

NOW = datetime(2026, 12, 11, 8, tzinfo=UTC)
IDS = ("sensor.", "binary_sensor.", "person.", "device_tracker.", "_")


async def test_reader_brief_names_entities_not_ids(data: DataAccess) -> None:
    result = await call(server(data, READER), "get_brief")
    assert result["period"] == "day"
    assert result["sentences"][0] == "In the last day the analysis found 1 unusual reading."
    assert result["sentences"][1] == "Energie in Technická was higher than usual."
    assert len(result["sentences"]) <= MAX_SENTENCES
    assert result["speech"] == " ".join(result["sentences"])
    # Without a store there is no profile (ADR 131 7a); the profile case is pinned in
    # test_guidelines_travel_with_every_data_result.
    assert result["answer_guidelines"] == ""
    assert result["answer_guidelines_set"] is None
    assert not any(part in result["speech"] for part in IDS)


async def test_reader_brief_leaves_out_hidden_entities(data: DataAccess) -> None:
    admin = await call(server(data, ADMIN), "get_brief", period="week")
    reader = await call(server(data, READER), "get_brief", period="week")
    assert "Jana" in admin["speech"]  # the anomaly a3 and the correlation f2
    assert "Jana" not in reader["speech"]
    assert "Energie in Technická was higher than usual." in reader["sentences"]
    assert "pattern" not in reader["speech"]  # f2 is hidden, f3 trivial


def test_brief_without_findings_view(data: DataAccess) -> None:
    access = Access(
        roles=("custom",),
        tools=frozenset({"get_brief"}),
        views=frozenset({"catalog_entity"}),
        max_rows=10,
        known_views=frozenset({"catalog_entity", "catalog_finding"}),
    )
    result = data.get_brief(access, now=datetime.now(UTC) + timedelta(days=5))
    # No finding and no time of the last run (the stale note) without catalog_finding.
    assert result["sentences"] == ["There are no analysis results to report yet."]


def test_brief_with_zero_row_limit_reads_nothing(data: DataAccess) -> None:
    access = Access(
        roles=("custom",),
        tools=frozenset({"get_brief"}),
        views=frozenset({"catalog_finding", "catalog_entity"}),
        max_rows=0,
        known_views=frozenset({"catalog_entity", "catalog_finding"}),
    )
    result = data.get_brief(access, period="week")
    assert result["sentences"] == ["There are no analysis results to report yet."]


def test_brief_row_limit_caps_named_findings(data: DataAccess) -> None:
    access = Access(
        roles=("custom",),
        tools=frozenset({"get_brief"}),
        views=frozenset({"catalog_finding", "catalog_entity"}),
        max_rows=1,
        known_views=frozenset({"catalog_entity", "catalog_finding"}),
    )
    result = data.get_brief(access, period="week")
    named = [s for s in result["sentences"][1:] if "than usual" in s or "together" in s]
    assert len(named) == 1


async def test_brief_rejects_unknown_period(data: DataAccess) -> None:
    with pytest.raises(ToolError):
        await call(server(data, READER), "get_brief", period="year")


async def test_tool_not_listed_without_role(data: DataAccess) -> None:
    with pytest.raises(ToolError):
        await call(server(data, []), "get_brief")


def finding(kind: str, **extra: Any) -> dict[str, Any]:
    return {"finding_type": kind, "entity_name": "Kitchen temperature", **extra}


def test_compose_nothing_new() -> None:
    assert compose([], {}, period="week", last_run=NOW, now=NOW) == [
        "Nothing new or unusual in the last week."
    ]


def test_compose_values_only_for_measurements() -> None:
    rows = [
        finding(
            "anomaly",
            entity_area="Kitchen",
            metric="mean",
            score=-5.0,
            observed=17.04,
            expected=21.5,
            unit="°C",
        ),
        finding("change_point", entity_name=None, metric="delta", score=3, observed=5, expected=1),
        finding("correlation", related_name="Oven\npower", related_area="Kitchen"),
        finding("correlation", related_name=None),
    ]
    out = compose(
        rows,
        {"anomaly": 1, "change_point": 1, "correlation": 3},
        period="day",
        last_run=NOW,
        now=NOW,
    )
    assert out == [
        "In the last day the analysis found 1 unusual reading, 1 lasting change and "
        "3 new patterns.",
        "Kitchen temperature was lower than usual, about 17 °C instead of 21.5 °C.",
        "One sensor changed lastingly up.",
        "Kitchen temperature and Oven power in Kitchen tend to move together.",
        "Ask for details to hear the rest.",
    ]


def test_compose_warns_when_analysis_is_stale() -> None:
    out = compose(
        [finding("anomaly", score=2)],
        {"anomaly": 1},
        period="day",
        last_run=NOW - timedelta(days=3),
        now=NOW,
    )
    assert out[-1] == "The last analysis ran 3 days ago, so this may be out of date."
    assert len(out) == 3


def test_compose_ignores_unknown_finding_types() -> None:
    out = compose([{"finding_type": "drift"}], {"drift": 2}, period="day", last_run=NOW, now=NOW)
    assert out == ["Nothing new or unusual in the last day."]


def test_compose_drops_non_finite_values_and_negative_zero() -> None:
    row = finding("anomaly", metric="mean", score=1, observed=float("inf"), expected=1.0)
    assert "inf" not in compose([row], {"anomaly": 1}, period="day", last_run=NOW, now=NOW)[1]
    row = finding("anomaly", metric="mean", score=-1, observed=-0.04, expected=1.0, unit="°C")
    assert (
        "about 0 °C instead of 1 °C"
        in compose([row], {"anomaly": 1}, period="day", last_run=NOW, now=NOW)[1]
    )


def test_compose_shortens_long_names() -> None:
    out = compose(
        [finding("anomaly", entity_name="x" * 200, score=1)],
        {"anomaly": 1},
        period="day",
        last_run=None,
        now=NOW,
    )
    assert len(out[1]) < 100
