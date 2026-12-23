"""M18 raises a class and never lowers it; values never show."""

import itertools
import time

import pytest

from spike.common.contract import Sensitivity
from spike.modules.sensitivity import ORDER, Hint, hint, raised
from spike.synth import Shape, make
from spike.synth.tests.contracts import ALL

PII, SECRET = Sensitivity.PII, Sensitivity.SECRET_ADJACENT
NONE, OPEN = Sensitivity.NONE, Sensitivity.UNCLASSIFIED


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("password", SECRET),
        ("userPassword", SECRET),
        ("USER_PWD", SECRET),
        ("refresh-tokens", SECRET),
        ("APIKey", SECRET),
        ("api_key", SECRET),
        ("SSHPrivateKey", SECRET),
        ("credentials", SECRET),
        ("owner", PII),
        ("ownerEmail", PII),
        ("initiated_by", PII),
        ("userName", PII),
        ("contacts", PII),
        ("client_key", OPEN),
        ("key", OPEN),
        ("host_name", OPEN),
        ("monkey", OPEN),
        ("authority_level", OPEN),
        ("powered_on", OPEN),
        ("", OPEN),
    ],
)
def test_names(name: str, expected: Sensitivity) -> None:
    assert hint(name).sensitivity is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("job failed, see someone@example.org", PII),
        ("EXAMPLE\\operator", PII),
        ("-----BEGIN RSA PRIVATE KEY-----", SECRET),
        ("https://user:word@backup.example.org/x", SECRET),
        ("run with password=hunter2", SECRET),
        ("Token: abc", SECRET),
        ("https://backup.example.org:443/a@b", OPEN),
        (b"password=hunter2", SECRET),
        (b"\xff\x00", OPEN),
        ("password expired", OPEN),
        ("C:\\Program Files", OPEN),
        (12, OPEN),
        (None, OPEN),
    ],
)
def test_one_value_among_many_is_enough_and_does_not_show(
    value: object, expected: Sensitivity
) -> None:
    found = hint("description", ["ordinary", value, "text"])
    assert found.sensitivity is expected
    text = value.decode("latin-1") if isinstance(value, bytes) else str(value)
    assert text not in str(found.rules)


@pytest.mark.parametrize(
    "part",
    ["a", "a.", "a@", "a-", "eyJ-", "eyJaaaaaaaa.", "a://a:", "token ", "-----BEGIN ", "\\a", " "],
)
def test_a_long_text_of_a_source_does_not_stop_the_check(part: str) -> None:
    start = time.process_time()
    hint("description", [part * (1_000_000 // len(part))])
    assert time.process_time() - start < 10


def test_a_class_only_rises() -> None:
    for current, new in itertools.product(ORDER, ORDER):
        result = raised(current, Hint(new, ("a rule",)))
        assert ORDER.index(result) >= ORDER.index(current)
        assert ORDER.index(result) >= ORDER.index(new)
        assert raised(current, Hint(new)) is current
    assert set(ORDER) == set(Sensitivity)
    assert raised(NONE, hint("note", ["a@example.org"])) is PII


def test_the_synthetic_sources_hold_no_personal_column_but_the_owner() -> None:
    data = make(Shape())
    for tables in (data["commcell"], data["cmdb"]):
        found = {
            (table, name)
            for table, rows in tables.items()
            for name in {name for row in rows for name in row}
            if hint(name, [row.get(name) for row in rows]).sensitivity is not OPEN
        }
        assert {name for _, name in found} == {"owner"}


def test_the_names_alone_find_what_the_contracts_say() -> None:
    columns = [c for d in ALL for c in d.columns]
    found = {c.name for c in columns if hint(c.name).sensitivity is PII}
    assert found == {c.name for c in columns if c.sensitivity is PII} == {"owner"}
