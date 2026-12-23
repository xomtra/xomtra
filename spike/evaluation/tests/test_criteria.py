from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from spike.evaluation.criteria import PATH, Criteria, load


def raw() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(PATH.read_text(encoding="utf-8"))
    return data


def test_the_thresholds_are_those_of_the_decision() -> None:
    criteria = load()
    # Annex P of ADR 138. A change here needs a new decision, not only a new number.
    assert {k: (v.statistic, v.minimum, v.repeats) for k, v in criteria.thresholds.items()} == {
        "ingest_agreement": ("point", 0.98, 2),
        "e_cv_accuracy_a3": ("low95", 0.60, 1),
        "e_cmdb_accuracy_a3": ("low95", 0.60, 1),
        "e_map_columns": ("point", 0.70, 1),
        "e_link_synthetic_precision": ("low95", 0.90, 0),
        "e_link_synthetic_recall": ("low95", 0.80, 0),
        "e_link_real_precision": ("point", 1.00, 1),
        "e_rec_synthetic_completeness": ("point", 0.95, 1),
        "e_rec_synthetic_precision": ("point", 0.95, 1),
        "e_rec_real_completeness": ("point", 0.90, 1),
        "e_rec_real_precision": ("point", 0.90, 1),
    }
    assert [k for k, v in criteria.thresholds.items() if not v.blocks] == ["e_map_columns"]
    assert {t.adr for t in criteria.thresholds.values()} == {"ADR-138"}
    assert criteria.budget_usd.total == 5.0
    assert criteria.model.id == "claude-haiku-5-5"
    assert criteria.answers_per_repetition == 140
    assert (criteria.limits.tool_calls, criteria.limits.context_tokens) == (15, 100_000)


@pytest.mark.parametrize(
    ("price", "repetitions"), [(0.008, 3), (0.0084, 2), (0.0125, 2), (0.02, 1), (0.026, None)]
)
def test_the_price_alone_sets_the_repetitions(price: float, repetitions: int | None) -> None:
    assert load().repetitions_for(price) == repetitions


@pytest.mark.parametrize("price", [0.0, -1.0, float("nan"), float("inf")])
def test_an_impossible_price_is_refused(price: float) -> None:
    with pytest.raises(ValueError, match="price"):
        load().repetitions_for(price)


def test_frozen_needs_the_number_the_rule_gives() -> None:
    data = raw()
    data["state"] = "frozen"
    with pytest.raises(ValidationError, match="without the number"):
        Criteria.model_validate(data)
    data["repetitions"] |= {"chosen": 3, "price_per_answer_usd": 0.02}
    with pytest.raises(ValidationError, match="another number"):
        Criteria.model_validate(data)
    data["repetitions"]["chosen"] = 1
    assert Criteria.model_validate(data).state == "frozen"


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
        ("state: open", "state: open\nstate: open"),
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
