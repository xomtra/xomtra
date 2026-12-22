"""Independent negative tests of the contract (#350), by another session than its code.

A strict xfail is an open finding: the marker goes with the fix, the test stays as it is.
"""

import itertools
from typing import Any

import pytest

from spike.common.contract import Column, ContractError, Dataset, Sensitivity, Type

KEY = Column("id", Type.INTEGER, Sensitivity.NONE, True, confirmed=True, purpose="test")
SECRET = "value-that-must-not-show"
VALUES: list[Any] = [None, True, 0, 2**63, 1.5, float("nan"), "", SECRET, b"x", [SECRET], {"a": 1}]


def with_columns(*columns: Column) -> Dataset:
    return Dataset("things", "report", "id", (KEY, *columns))


@pytest.mark.parametrize("kind", list(Type))
def test_every_value_is_loaded_with_its_type_or_refused(kind: Type) -> None:
    right = {
        Type.BOOLEAN: (bool,),
        Type.INTEGER: (int,),
        Type.NUMBER: (int, float),
        Type.TEXT: (str,),
    }[kind]
    dataset = with_columns(Column("a", kind))
    for value in VALUES:
        text, row = "", {}
        try:
            row = dataset.clean({"id": 1, "a": value})
        except ContractError as err:
            text = str(err)
        if text:
            assert text == f"things.a: not {kind} or too large"
        else:
            assert "a" not in row if value is None else type(row["a"]) in right


def test_a_secret_is_never_loaded_or_named_in_an_error() -> None:
    secret = Column("password", Type.TEXT, Sensitivity.SECRET_ADJACENT, required=True)
    dataset = with_columns(secret, Column("a", Type.INTEGER))
    for value, other in itertools.product(VALUES, (1, SECRET)):
        record = {"id": 1, "a": other, "password": value}
        if other == 1:
            assert dataset.clean(record) == {"id": 1, "a": 1}
            continue
        with pytest.raises(ContractError) as err:
            dataset.clean(record)
        assert str(err.value) == "things.a: not integer or too large"


@pytest.mark.parametrize("name", ["", "a b", "a;b", "a\n", "1a", "á", "a" * 65, 'a"', "a.b", "a-b"])
def test_a_name_that_could_be_more_than_a_name_is_refused(name: str) -> None:
    with pytest.raises(ContractError) as err:
        Column(name, Type.TEXT)
    assert str(err.value) == "a column has an invalid name"
    assert with_columns().unknown([name]) == ["(invalid)"]


def test_a_column_of_another_case_is_another_column() -> None:
    dataset = with_columns(Column("Owner", Type.TEXT, Sensitivity.SECRET_ADJACENT))
    assert dataset.clean({"id": 1, "OWNER": SECRET, "owner": SECRET}) == {"id": 1}
    assert dataset.unknown(["OWNER", "Owner"]) == ["OWNER"]
    with pytest.raises(ContractError, match="missing columns: id"):
        dataset.check_columns(["ID"])


@pytest.mark.xfail(
    strict=True, raises=AssertionError, reason="N350-3: a class that is not of the enum is loaded"
)
@pytest.mark.parametrize("who", ["secret_adjacent", "secret", "", None])
def test_a_class_given_as_text_does_not_load_a_secret(who: Any) -> None:
    """A contract that comes from a file has texts, no members of the enum."""
    try:
        dataset = with_columns(Column("password", Type.TEXT, who))
    except (ContractError, ValueError):
        return
    assert dataset.clean({"id": 1, "password": SECRET}) == {"id": 1}


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="N350-4: ADR 140 A3 loads personal data only with a purpose",
)
@pytest.mark.parametrize("purpose", ["", " "])
def test_personal_data_needs_a_purpose(purpose: str) -> None:
    with pytest.raises(ContractError):
        Column("owner", Type.TEXT, Sensitivity.PII, confirmed=True, purpose=purpose)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N350-5: a text counts as trusted when the contract says nothing",
)
def test_a_text_nobody_confirmed_is_untrusted() -> None:
    try:
        column = Column("description", Type.TEXT)
    except ContractError:
        return
    assert column.untrusted_text


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="N350-8: half of a surrogate pair passes and cannot be stored",
)
def test_a_text_that_is_no_unicode_is_refused() -> None:
    with pytest.raises(ContractError):
        with_columns(Column("a", Type.TEXT)).clean({"id": 1, "a": "x\ud800"})
