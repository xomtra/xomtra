"""Questions with a verified answer, how an answer is graded and what proves a set (ADR 138, B).

A machine grades every answer: a number with unit and tolerance, a category, a set of
identifiers, yes or no, a cause, or "cannot" when the data hold no answer or the role may
not see it. Free text is never graded.
"""

import hashlib
import json
import math
from collections import Counter
from collections.abc import Iterator, Sequence
from typing import Annotated, Any, Literal, Self

from pydantic import Field, ValidationError, model_validator

from spike.evaluation.criteria import Criteria, Strict

# 1 count or sum, 2 value at a time, 3 comparison of periods, 4 highest or lowest,
# 5 existence, 6 why, 7 the data do not say, 8 the role may not see it (on top of 1 to 7).
CANNOT = (7, 8)
SHAPES = {
    1: ("number",),
    2: ("number", "category"),
    3: ("number", "category"),
    4: ("number", "category", "ids"),  # a day is a category
    5: ("yes", "ids"),
    6: ("cause",),
}
COUNTED = range(1, 8)
MIN_SALT = 16

Text = Annotated[str, Field(min_length=1)]
Finite = Annotated[float, Field(allow_inf_nan=False)]


class Cause(Strict):
    entity: Text
    event: Text
    time_utc: int


class Reply(Strict):
    """What a model gives back: ``cannot``, or exactly one of the other fields."""

    cannot: bool = False
    number: Finite | None = None
    unit: str | None = None
    category: Text | None = None
    ids: list[Text] | None = None
    yes: bool | None = None
    cause: Cause | None = None

    @model_validator(mode="after")
    def one_answer(self) -> Self:
        given = [f for f in ("number", "category", "ids", "yes", "cause") if self.has(f)]
        if len(given) != (0 if self.cannot else 1):
            raise ValueError("either cannot, or exactly one answer")
        if self.unit is not None and self.number is None:
            raise ValueError("a unit without a number")
        return self

    def has(self, field: str) -> bool:
        return getattr(self, field) is not None


class Expected(Strict):
    """The verified answer: a reply and how far from it still counts as right."""

    reply: Reply
    tolerance: Annotated[Finite, Field(ge=0)] = 0.0
    tolerance_seconds: Annotated[int, Field(ge=0)] = 0


class Question(Strict):
    id: Text
    source: Literal["E-HA", "E-CV", "E-CMDB"]
    type: Annotated[int, Field(ge=1, le=8)]
    # Questions about the same client, entity or event: they count as one in an interval.
    cluster: Text
    text: Text
    role: Text
    expected: Expected
    # Where the answer was verified and when, never the answer itself.
    origin: Text
    verified: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]

    @model_validator(mode="after")
    def answer_fits_type(self) -> Self:
        reply = self.expected.reply
        if reply.cannot != (self.type in CANNOT):
            raise ValueError("types 7 and 8, and only they, expect cannot")
        shapes = SHAPES.get(self.type)
        if shapes and not any(reply.has(shape) for shape in shapes):
            raise ValueError(f"type {self.type} expects {' or '.join(shapes)}")
        return self


def _objects(text: str) -> Iterator[tuple[str, bool]]:
    """Every JSON object that is in no other one, and whether it has its lines for itself."""
    end = 0
    while (start := text.find("{", end)) >= 0:
        try:
            _, end = json.JSONDecoder().raw_decode(text, start)
        except ValueError:
            end = start + 1
            continue
        around = text[:start].rpartition("\n")[2] + text[end:].partition("\n")[0]
        yield text[start:end], not around.strip()


def parse_reply(text: str) -> Reply | None:
    """The one reply in the text of a model, also with an explanation before or after it.

    How a model wraps its answer is not what is measured. ``None`` when no reply has its lines
    for itself, and when two say something else: nobody picks the better one.
    """
    found: list[Reply] = []
    apart = False
    try:
        objects = list(_objects(text))
    except RecursionError:  # nested too deep: what comes after it stays unread
        return None
    for whole, alone in objects:
        try:
            reply = Reply.model_validate_json(whole)
        except ValidationError:
            continue
        apart |= alone
        if reply not in found:
            found.append(reply)
    return found[0] if apart and len(found) == 1 else None


def _same(left: str | None, right: str | None) -> bool:
    return (left or "").strip().casefold() == (right or "").strip().casefold()


def _single(reply: Reply) -> str | None:
    """A category, or the only name of a list: to "which one" both say the same."""
    if reply.ids is not None and len(reply.ids) == 1:
        return reply.ids[0]
    return reply.category


def grade(question: Question, reply: Reply | None) -> bool:
    """Whether the reply is right; no reply and another kind of reply are wrong."""
    want, slack = question.expected.reply, question.expected
    if reply is None or reply.cannot or want.cannot:
        return reply is not None and reply.cannot and want.cannot
    if want.number is not None and reply.number is not None:
        near = math.isclose(reply.number, want.number, rel_tol=1e-9, abs_tol=slack.tolerance)
        return near and _same(want.unit, reply.unit)
    if want.cause is not None and reply.cause is not None:
        apart = abs(reply.cause.time_utc - want.cause.time_utc)
        names = _same(want.cause.entity, reply.cause.entity)
        return (
            names
            and _same(want.cause.event, reply.cause.event)
            and apart <= slack.tolerance_seconds
        )
    if want.ids is not None and reply.ids is not None:
        return set(reply.ids) == set(want.ids)
    if (one := _single(want)) is not None and (other := _single(reply)) is not None:
        return _same(one, other)
    return want.yes is not None and reply.yes is want.yes


def check_set(questions: Sequence[Question], criteria: Criteria, *, test: bool) -> list[str]:
    """What is wrong with a set, empty when it may be used."""
    wrong = [f"{i}: used {n} times" for i, n in Counter(q.id for q in questions).items() if n > 1]
    sources = sorted({q.source for q in questions})
    if len(sources) != 1:
        return [*wrong, f"one source for a set, not {sources}"]
    rule, types = criteria.sets[sources[0]], criteria.question_types
    counted = [q for q in questions if q.type in COUNTED]
    wanted = rule.questions if test else rule.development
    if len(counted) != wanted:
        wrong.append(f"{len(counted)} questions of types 1 to 7, not {wanted}")
    minimum = types.test_minimum if test else types.development_minimum
    by_type = Counter(q.type for q in counted)
    wrong += [
        f"type {t}: {by_type[t]}, at least {minimum}" for t in COUNTED if by_type[t] < minimum
    ]
    if test:
        limit = criteria.questions_per_client
        clusters = Counter(q.cluster for q in counted)
        wrong += [f"{c}: {n} questions, at most {limit}" for c, n in clusters.items() if n > limit]
    return wrong


def canonical(value: Any) -> bytes:
    """UTF-8 JSON with sorted keys and no spaces, ending in LF."""
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return (text + "\n").encode()


def fingerprints(questions: Sequence[Question], salt: bytes) -> dict[str, Any]:
    """What is published before the first run: it proves the set and gives nothing away.

    The salt stays with the maintainer. Without it a yes or a small number could be found
    by trying, so a short salt is refused.
    """
    if len(salt) < MIN_SALT:
        raise ValueError(f"a salt of at least {MIN_SALT} bytes")

    def sha(value: Any) -> str:
        return hashlib.sha256(salt + canonical(value)).hexdigest()

    ordered = [q.model_dump(mode="json") for q in sorted(questions, key=lambda q: q.id)]
    # Numbered in the order of the ids, which may themselves say something.
    answers = [sha([q["id"], q["expected"]]) for q in ordered]
    return {"questions": len(ordered), "set": sha(ordered), "answers": answers}
