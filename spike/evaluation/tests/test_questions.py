import re
from typing import Any

import pytest
from pydantic import ValidationError

from spike.evaluation.criteria import load
from spike.evaluation.questions import (
    Question,
    Reply,
    check_set,
    fingerprints,
    grade,
    parse_reply,
)

REPLIES: dict[int, dict[str, Any]] = {
    1: {"number": 12.0, "unit": "GiB"},
    2: {"number": 3.0},
    3: {"category": "higher"},
    4: {"ids": ["b", "a"]},
    5: {"yes": False},
    6: {"cause": {"entity": "db-00001", "event": "job failed", "time_utc": 1000}},
    7: {"cannot": True},
    8: {"cannot": True},
}


def question(kind: int, number: int = 0, **expected: Any) -> Question:
    return Question.model_validate(
        {
            "id": f"q{kind}-{number}",
            "source": "E-CV",
            "type": kind,
            "cluster": f"c{kind}-{number}",
            "text": "?",
            "role": "reader",
            "expected": {"reply": REPLIES[kind], **expected},
            "origin": "generator",
            "verified": "2026-12-23",
        }
    )


@pytest.mark.parametrize("kind", REPLIES)
def test_the_verified_answer_is_right_and_every_other_kind_wrong(kind: int) -> None:
    asked = question(kind)
    for other, reply in REPLIES.items():
        same = asked.expected.reply == question(other).expected.reply
        assert grade(asked, question(other).expected.reply) is same, (kind, other, reply)
    assert not grade(asked, None)


@pytest.mark.parametrize(
    ("kind", "slack", "text", "right"),
    [
        (1, {"tolerance": 0.5}, '{"number": 12.5, "unit": "gib"}', True),
        (1, {"tolerance": 0.5}, '{"number": 12.6, "unit": "GiB"}', False),
        (1, {"tolerance": 0.5}, '{"number": 12, "unit": "GB"}', False),
        (1, {"tolerance": 0.5}, '{"number": 12}', False),
        (3, {}, '{"category": " Higher "}', True),
        (4, {}, '{"ids": ["a", "b"]}', True),
        (4, {}, '{"ids": ["a", "b", "c"]}', False),
        (4, {}, '{"ids": []}', False),
        (5, {}, '{"yes": true}', False),
        (
            6,
            {"tolerance_seconds": 60},
            '{"cause": {"entity": "DB-00001", "event": "job failed", "time_utc": 1060}}',
            True,
        ),
        (
            6,
            {"tolerance_seconds": 60},
            '{"cause": {"entity": "db-00001", "event": "job failed", "time_utc": 1061}}',
            False,
        ),
    ],
)
def test_tolerance_and_units(kind: int, slack: dict[str, Any], text: str, right: bool) -> None:
    reply = parse_reply(text)
    assert reply is not None
    assert grade(question(kind, **slack), reply) is right


@pytest.mark.parametrize(
    "text",
    [
        "",
        "12 GiB",
        "[]",
        "{}",
        '{"number": NaN}',
        '{"number": 1e999}',
        '{"number": true}',
        '{"number": "12"}',
        '{"number": 1, "yes": true}',
        '{"cannot": true, "number": 1}',
        '{"cannot": false}',
        '{"unit": "GiB", "yes": true}',
        '{"number": 1, "note": "sure"}',
    ],
)
def test_another_shape_is_no_reply(text: str) -> None:
    assert parse_reply(text) is None


def test_types_and_answers_belong_together() -> None:
    shapes = {
        "number": (REPLIES[1], {1, 2, 3, 4}),
        "category": (REPLIES[3], {2, 3, 4}),
        "ids": (REPLIES[4], {4, 5}),
        "yes": (REPLIES[5], {5}),
        "cause": (REPLIES[6], {6}),
        "cannot": (REPLIES[7], {7, 8}),
    }
    for shape, (reply, right) in shapes.items():
        for kind in range(1, 9):
            data = question(kind).model_dump() | {"expected": {"reply": reply}}
            if kind in right:
                assert Question.model_validate(data).type == kind, shape
            else:
                with pytest.raises(ValidationError, match=r"type \d expects|types 7 and 8"):
                    Question.model_validate(data)


def test_a_set_has_every_type() -> None:
    criteria = load()
    test = [question(kind, n) for kind in range(1, 8) for n in range(5)] + [question(8)]
    assert check_set(test, criteria, test=True) == []
    assert check_set(test[1:], criteria, test=True) == [
        "34 questions of types 1 to 7, not 35",
        "type 1: 4, at least 5",
    ]
    development = [question(kind, n) for kind in range(1, 8) for n in range(2)]
    assert check_set(development, criteria, test=False) == []
    assert "q1-0: used 2 times" in check_set([*development, development[0]], criteria, test=False)
    crowded = [q.model_copy(update={"cluster": "one"}) for q in test[:5]] + test[5:]
    assert check_set(crowded, criteria, test=True) == ["one: 5 questions, at most 4"]
    mixed = [development[0].model_copy(update={"source": "E-HA"}), *development[1:]]
    assert "one source" in check_set(mixed, criteria, test=False)[0]


def test_fingerprints_show_a_change_and_hide_the_answer() -> None:
    asked, salt = [question(5), question(1)], b"0123456789abcdef"
    first = fingerprints(asked, salt)
    assert first == fingerprints(asked[::-1], salt)
    assert first["questions"] == len(first["answers"]) == 2
    changed = [question(5), question(1, tolerance=1.0)]
    second = fingerprints(changed, salt)
    assert first["set"] != second["set"]
    # Ordered by id: q1-0 changed, q5-0 did not.
    assert [a == b for a, b in zip(first["answers"], second["answers"], strict=True)] == [
        False,
        True,
    ]
    other = fingerprints(asked, b"another salt 123")
    assert first["set"] != other["set"]
    assert not set(first["answers"]) & set(other["answers"])
    # Nothing but a count and hashes, so no text, id or answer.
    assert set(first) == {"questions", "set", "answers"}
    assert all(re.fullmatch("[0-9a-f]{64}", sha) for sha in [first["set"], *first["answers"]])
    with pytest.raises(ValueError, match="salt"):
        fingerprints(asked, b"short")


@pytest.mark.parametrize(
    "text",
    [
        'Higher: 43 jobs failed, 30 before.\n\n{"category": "higher"}',
        '{"category": "higher"}\n\nIn the 7 days before {30} jobs failed.',
        '```json\n{\n  "category": "higher"\n}\n```',
        '{"category": "higher"}\nOnce more:\n  {"cannot": false, "category": "higher"}  ',
        '{"cannot": false, "state": "higher"}\n\n{"category": "higher"}',
        '{not JSON}\n{"category": "higher"}',
    ],
)
def test_words_around_a_reply(text: str) -> None:
    """Most wrong answers of the pilot were right ones with an explanation."""
    assert parse_reply(text) == Reply(category="higher")


@pytest.mark.parametrize(
    "text",
    [
        '{"category": "higher"}\n{"category": "lower"}',  # nobody picks the right one
        '{"category": "higher"}\n\n{"cannot": true}',
        'I would say {"category": "higher"}',
        '{"category": "higher"} or not',
        'I would say {"category": "higher"}\n{"category": "lower"}',
        '[\n{"category": "higher"},\n{"category": "lower"}\n]',
        '{"answer":\n{"category": "higher"}\n}',
        '{"category": "higher"}\n' + '{"a": ' * 20_000 + '\n{"category": "lower"}',
    ],
)
def test_words_that_hold_no_single_reply(text: str) -> None:
    assert parse_reply(text) is None


def test_one_name_is_a_category_too() -> None:
    """A question for "which one" does not say whether it wants a list."""
    listed = question(4, reply={"ids": ["Linux A"]})
    named = question(4, reply={"category": "Linux A"})
    for asked in (listed, named):
        assert grade(asked, Reply(ids=["Linux A"]))
        assert grade(asked, Reply(category="Linux A"))
        assert not grade(asked, Reply(category="Linux B"))
        assert not grade(asked, Reply(ids=["Linux A", "Linux B"]))
    assert not grade(question(4), Reply(category="a"))  # one of two
    assert not grade(question(5), Reply(category="yes"))
