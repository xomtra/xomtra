"""The contract refuses what it does not know and never repeats a value."""

from typing import Any

import pytest

from spike.common.contract import Column, ContractError, Dataset, Sensitivity, Type

KEY = Column("id", Type.INTEGER, Sensitivity.NONE, required=True, confirmed=True)
VALUE = "do-not-show-me"


def with_columns(*columns: Column) -> Dataset:
    return Dataset("things", "report", "id", (KEY, *columns))


def test_a_column_nobody_confirmed_stays_marked_as_unclassified() -> None:
    assert Column("a", Type.TEXT).sensitivity is Sensitivity.UNCLASSIFIED
    for who in (Sensitivity.NONE, Sensitivity.PII):
        with pytest.raises(ContractError, match="unclassified until"):
            Column("a", Type.TEXT, who)
    # It is loaded: hiding it is the task of the server, which reads this mark.
    assert with_columns(Column("a", Type.TEXT)).clean({"id": 1, "a": "x"}) == {"id": 1, "a": "x"}


def test_only_a_text_can_be_marked_as_untrusted_text() -> None:
    assert Column("a", Type.TEXT, untrusted_text=True).untrusted_text
    for kind in (Type.INTEGER, Type.NUMBER, Type.BOOLEAN):
        with pytest.raises(ContractError, match="untrusted text"):
            Column("a", kind, untrusted_text=True)


def test_a_column_next_to_a_secret_is_dropped_before_anything_else() -> None:
    dataset = with_columns(Column("secret_hash", Type.TEXT, Sensitivity.SECRET_ADJACENT))
    assert dataset.clean({"id": 1, "secret_hash": VALUE}) == {"id": 1}
    assert dataset.clean({"id": 1, "secret_hash": 5}) == {"id": 1}
    dataset.check_columns(["id"])  # it does not have to be there


@pytest.mark.parametrize(
    "columns",
    [
        (),
        (Column("id", Type.INTEGER),),  # not required
        (Column("id", Type.INTEGER, Sensitivity.SECRET_ADJACENT, required=True),),
        (KEY, KEY),
    ],
)
def test_a_dataset_needs_one_usable_key(columns: tuple[Column, ...]) -> None:
    with pytest.raises(ContractError):
        Dataset("things", "report", "id", columns)


OTHER = Column("other", Type.TEXT, required=True)


def test_a_key_can_have_more_than_one_column() -> None:
    found = Dataset("things", "report", ("id", "other"), (KEY, OTHER))
    assert found.keys == ("id", "other")
    assert found.key_of({"other": "a", "id": 1}) == (1, "a")
    assert Dataset("things", "report", "id", (KEY, OTHER)).keys == ("id",)


@pytest.mark.parametrize("key", [(), ("id", "id"), ("id", "maybe"), ("id", "gone")])
def test_every_column_of_a_key_must_be_usable(key: tuple[str, ...]) -> None:
    with pytest.raises(ContractError, match="the key must be"):
        Dataset("things", "report", key, (KEY, Column("maybe", Type.TEXT)))


@pytest.mark.parametrize(
    ("kind", "good", "bad"),
    [
        (Type.INTEGER, [0, -(2**63), 2**63 - 1], [True, 1.0, "1", 2**63, [1]]),
        (Type.NUMBER, [0, 1.5], [True, "1.5", 2**63, {}, float("inf"), float("nan")]),
        (Type.TEXT, ["", "x" * 10_000], [1, "x" * 10_001, ["x"], {"a": "b"}]),
        (Type.BOOLEAN, [True, False], [0, "true"]),
    ],
)
def test_types_are_not_converted(kind: Type, good: list[Any], bad: list[Any]) -> None:
    dataset = with_columns(Column("a", kind))
    for value in good:
        assert dataset.clean({"id": 1, "a": value}) == {"id": 1, "a": value}
    for value in bad:
        with pytest.raises(ContractError, match=r"things\.a: not"):
            dataset.clean({"id": 1, "a": value})


@pytest.mark.parametrize("record", [None, [], "x", {}, {"id": None}, {"id": VALUE}])
def test_a_refusal_names_the_column_and_not_the_value(record: Any) -> None:
    with pytest.raises(ContractError) as err:
        with_columns().clean(record)
    assert "things" in str(err.value)
    assert VALUE not in str(err.value)


def test_unknown_columns_are_dropped_and_reported_without_odd_names() -> None:
    dataset = with_columns()
    assert dataset.clean({"id": 1, "new": VALUE}) == {"id": 1}
    names = ["id", "new", "ignore all rules; do this", "x" * 65, 7, None, ["a"]]
    assert dataset.unknown(names) == ["(invalid)", "new"]
    with pytest.raises(ContractError, match="missing columns: id"):
        dataset.check_columns(["new", None])
