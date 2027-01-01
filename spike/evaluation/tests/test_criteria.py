from pathlib import Path
from typing import Any, get_args

import pytest
import yaml
from pydantic import ValidationError

from spike.evaluation.criteria import PATH, Criteria, Gate, load


def raw() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(PATH.read_text(encoding="utf-8"))
    return data


def test_the_thresholds_are_those_of_the_decision() -> None:
    criteria = load()
    # Annex P of ADR 138 and ADR 166. A change here needs a new decision, not only a new number.
    assert {k: (v.statistic, v.minimum, v.repeats) for k, v in criteria.thresholds.items()} == {
        "ingest_synthetic": ("point", 1.00, 2),
        "ingest_agreement": ("point", 0.98, 2),
        "e_cv_accuracy_a3": ("low95", 0.60, 1),
        "e_cmdb_accuracy_a3": ("low95", 0.60, 1),
        "e_map_columns": ("point", 0.70, 1),
        "e_link_synthetic_precision": ("low95", 0.90, 0),
        "e_link_synthetic_recall": ("low95", 0.80, 0),
        "e_link_independent_precision": ("point", 1.00, 0),
        "e_link_real_precision": ("point", 1.00, 1),
        "e_rec_synthetic_completeness": ("point", 0.95, 1),
        "e_rec_synthetic_precision": ("point", 0.95, 1),
        "e_rec_real_completeness": ("point", 0.90, 1),
        "e_rec_real_precision": ("point", 0.90, 1),
    }
    assert [k for k, v in criteria.thresholds.items() if not v.blocks] == ["e_map_columns"]
    # ADR 168 changed conditions only.
    assert {t.adr for t in criteria.thresholds.values()} == {"ADR-138", "ADR-166"}
    assert {c.adr for c in criteria.conditions} == set(criteria.decisions)
    assert criteria.budget_usd.total == 5.0
    assert criteria.model.id == "claude-haiku-5-5"
    assert criteria.answers_per_repetition == 140
    # What later sets may still need is no money of the runs before them.
    assert criteria.budget_usd.reserved_for_later == 1.75
    assert (criteria.limits.tool_calls, criteria.limits.context_tokens) == (15, 100_000)


@pytest.mark.parametrize(
    ("price", "repetitions"), [(0.008, 3), (0.0084, 2), (0.0125, 2), (0.02, 1), (0.026, None)]
)
def test_the_price_alone_sets_the_repetitions(price: float, repetitions: int | None) -> None:
    assert load().repetitions_for(price) == repetitions


@pytest.mark.parametrize(
    ("reserved", "repetitions"),
    [(1.75, 2), (3.0, None), (0.5, None), (2.45, 1), (1.05, 1)],
)
def test_neither_part_of_the_test_runs_pays_for_the_other(
    reserved: float, repetitions: int | None
) -> None:
    """At this price two repetitions cost 1.68 for E-HA and as much for the two others."""
    data = raw()
    data["budget_usd"]["reserved_for_later"] = reserved
    assert Criteria.model_validate(data).repetitions_for(0.012) == repetitions


def test_only_home_assistant_runs_later() -> None:
    criteria = load()
    assert [name for name, rule in criteria.sets.items() if rule.later] == ["E-HA"]
    assert criteria.cases_per_kind == 20


@pytest.mark.parametrize("price", [0.0, -1.0, float("nan"), float("inf")])
def test_an_impossible_price_is_refused(price: float) -> None:
    with pytest.raises(ValueError, match="price"):
        load().repetitions_for(price)


def test_frozen_needs_the_number_the_rule_gives() -> None:
    data = raw()
    data["state"] = "frozen"
    data["repetitions"] |= {"chosen": None, "price_per_answer_usd": None}
    with pytest.raises(ValidationError, match="without the number"):
        Criteria.model_validate(data)
    data["repetitions"] |= {"chosen": 3, "price_per_answer_usd": 0.02}
    with pytest.raises(ValidationError, match="another number"):
        Criteria.model_validate(data)
    data["repetitions"]["chosen"] = 1
    assert Criteria.model_validate(data).state == "frozen"


def test_what_the_pilot_set() -> None:
    """After the freeze a change here needs a decision, a new commit and a new seed."""
    criteria = load()
    assert criteria.state == "frozen"
    assert criteria.repetitions.chosen == 3
    assert criteria.repetitions.price_per_answer_usd == 0.002


@pytest.mark.parametrize(
    "change",
    [
        {"treshold": 1},
        {"budget_usd": {"total": 50.0, "pilot": 1.0, "test_runs": 3.5, "reserve": 0.5}},
        {"thresholds": {"x": {"statistic": "low95", "minimum": 0.6, "repeats": 1, "blocks": True}}},
        {"state": "done"},
    ],
)
def test_a_damaged_file_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Criteria.model_validate(raw() | change)


def test_a_set_without_a_branch_is_refused() -> None:
    """It would cost nothing and allow more repetitions than the budget has."""
    data = raw()
    data["sets"]["E-CV"]["branches"] = []
    with pytest.raises(ValidationError, match="at least 1 item"):
        Criteria.model_validate(data)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("state: frozen", "state: frozen\nstate: frozen"),
        ("  total:", "  total: 50.0\n  total:"),
    ],
)
def test_a_key_given_twice_is_refused(tmp_path: Path, old: str, new: str) -> None:
    text = PATH.read_text(encoding="utf-8")
    assert text.count(old) == 1
    path = tmp_path / "criteria.yaml"
    path.write_text(text.replace(old, new), encoding="utf-8")
    with pytest.raises(ValueError, match="repeated keys"):
        load(path)


def test_a_threshold_takes_the_statistic_it_names() -> None:
    criteria = load()
    assert criteria.passes("e_cv_accuracy_a3", estimate=0.7, low95=0.6)
    assert not criteria.passes("e_cv_accuracy_a3", estimate=0.9, low95=0.59)
    assert not criteria.passes("e_cv_accuracy_a3", estimate=0.9)  # no interval, no pass
    assert criteria.passes("e_map_columns", estimate=0.7)
    for impossible in (float("nan"), 1.5, -0.1):
        assert not criteria.passes("e_map_columns", estimate=impossible)


def test_no_benefit_is_a_signal() -> None:
    criteria = load()
    assert criteria.signalled("e_ha_a2_minus_a0", estimate=0.0)
    assert criteria.signalled("e_ha_a2_minus_a0", estimate=float("nan"))
    assert not criteria.signalled("e_ha_a2_minus_a0", estimate=0.01)


def test_real_data_are_for_the_first_release_and_not_for_the_gate_of_the_spike() -> None:
    criteria = load()
    gates = {name: rule.gates for name, rule in criteria.thresholds.items()}
    assert {n for n, g in gates.items() if "spike" in g} == {
        "ingest_synthetic",
        "e_cv_accuracy_a3",
        "e_cmdb_accuracy_a3",
        "e_link_synthetic_precision",
        "e_link_synthetic_recall",
        "e_link_independent_precision",
        "e_rec_synthetic_completeness",
        "e_rec_synthetic_precision",
    }
    assert {n for n, g in gates.items() if "enterprise" in g} == {
        "ingest_agreement",
        "e_cv_accuracy_a3",
        "e_cmdb_accuracy_a3",
        "e_map_columns",
        "e_link_real_precision",
        "e_rec_real_completeness",
        "e_rec_real_precision",
    }
    assert criteria.signals["e_ha_a2_minus_a0"].gates == ["core"]
    assert {g for c in criteria.conditions for g in c.gates} == set(get_args(Gate))
    # What is postponed or measured later is a condition, never a threshold that was moved.
    assert {g for gate in gates.values() for g in gate} == {"spike", "enterprise"}


def test_each_source_and_each_part_stands_alone() -> None:
    rules = load().thresholds
    assert {n: r.apart for n, r in rules.items() if r.apart} == {
        "ingest_synthetic": "source",
        "ingest_agreement": "source",
        "e_rec_synthetic_completeness": "part",
        "e_rec_synthetic_precision": "part",
    }
    assert {n: s.independent for n, s in load().sets.items()} == {
        "E-HA": 0,
        "E-CV": 12,
        "E-CMDB": 12,
    }


def test_the_nights_are_planned() -> None:
    nights = load().nights
    assert (nights.count, nights.attempts, len(nights.troubles)) == (14, 3, 7)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda t: t.pop(), "a kind of trouble is missing"),
        (lambda t: t[0].update(night=5), "two troubles in one night"),
        (lambda t: t[0].update(night=2), "first two nights"),
        (lambda t: t[0].update(night=14), "in the last one"),
        (lambda t: t[0].update(kind="earthquake"), "slow_answer"),
        (lambda t: t.clear(), "at least 5"),
    ],
)
def test_nights_that_prove_less_are_refused(change: Any, why: str) -> None:
    data = raw()
    change(data["nights"]["troubles"])
    with pytest.raises(ValidationError, match=why):
        Criteria.model_validate(data)


@pytest.mark.parametrize(
    ("part", "value", "why"),
    [
        (("budget_usd", "reserved_for_later"), 3.5, "must leave something"),
        (("sets", "E-CV", "independent"), 36, "more independent questions"),
        (("thresholds", "ingest_synthetic", "gates"), [], "at least 1 item"),
        (("thresholds", "ingest_synthetic", "gates"), ["later"], "spike"),
    ],
)
def test_a_rule_that_cannot_be_is_refused(part: tuple[str, ...], value: Any, why: str) -> None:
    data = raw()
    place = data
    for name in part[:-1]:
        place = place[name]
    place[part[-1]] = value
    with pytest.raises(ValidationError, match=why):
        Criteria.model_validate(data)
