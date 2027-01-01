"""Reads ``docs/evaluation/llm-answers-criteria.yaml`` and applies its rules (ADR 138, 166).

An unknown, missing or repeated key is refused: a criterion with a typing error must not be ignored.
"""

import math
from pathlib import Path
from typing import Annotated, Any, Literal, Self, get_args

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

PATH = Path(__file__).parents[2] / "docs/evaluation/llm-answers-criteria.yaml"

Share = Annotated[float, Field(ge=0, le=1)]
Usd = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=1)]
Adr = Annotated[str, Field(pattern=r"^ADR-\d{3}$")]
Statistic = Literal["low95", "point"]
Branch = Literal["A0", "A1", "A2", "A3"]
# What needs it: the gate of the spike, the start of the core, the rule that links the sources,
# the first real source, the first release for companies.
Gate = Literal["spike", "core", "links", "real_data", "enterprise"]
Kind = Literal[
    "slow_answer", "short_page", "expired_token", "cmdb_down",
    "late_job", "changed_job", "renamed_client",
]  # fmt: skip


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Model(Strict):
    id: str
    effort: Literal["low", "medium", "high"]


class SetRule(Strict):
    questions: Count
    development: Count
    branches: Annotated[list[Branch], Field(min_length=1)]
    independent: Annotated[int, Field(ge=0)] = 0  # of ``questions``, by another session
    later: bool = False  # it runs after the gate of the spike, from its own part of the budget

    @model_validator(mode="after")
    def part_of_the_set(self) -> Self:
        if self.independent > self.questions:
            raise ValueError("more independent questions than questions")
        return self


class QuestionTypes(Strict):
    test_minimum: Count
    development_minimum: Count


class Limits(Strict):
    tool_calls: Count
    context_tokens: Count
    infrastructure_retries: Annotated[int, Field(ge=0)]


class Budget(Strict):
    total: Usd
    pilot: Usd
    test_runs: Usd
    reserve: Usd
    reserved_for_later: Usd  # of test_runs, for the sets that run after the gate

    @model_validator(mode="after")
    def adds_up(self) -> Self:
        if self.reserved_for_later >= self.test_runs:
            raise ValueError("reserved_for_later must leave something of test_runs")
        if not math.isclose(self.pilot + self.test_runs + self.reserve, self.total):
            raise ValueError("pilot, test_runs and reserve must add up to total")
        return self


class Repetitions(Strict):
    allowed: list[Count]
    chosen: Count | None
    price_per_answer_usd: Usd | None


class Interval(Strict):
    level: Annotated[float, Field(ge=0.95, le=0.95)]  # low95 depends on it
    method: Literal["cluster_posterior", "cluster_bootstrap"]
    bootstrap_resamples: Count
    seed: int


class Trouble(Strict):
    night: Count
    kind: Kind


class Nights(Strict):
    """The nights of the rehearsal and what goes wrong in them, chosen before the freeze."""

    count: Count
    attempts: Count
    troubles: Annotated[list[Trouble], Field(min_length=5)]

    @model_validator(mode="after")
    def can_be_planned(self) -> Self:
        planned = [t.night for t in self.troubles]
        if len(set(planned)) != len(planned):
            raise ValueError("two troubles in one night")
        # A late or changed row needs nights before it, and every trouble a good night after it.
        if min(planned) < 3 or max(planned) >= self.count:
            raise ValueError("a trouble in the first two nights or in the last one")
        if {t.kind for t in self.troubles} != set(get_args(Kind)):
            raise ValueError("a kind of trouble is missing")
        return self


class Threshold(Strict):
    adr: Adr
    gates: Annotated[list[Gate], Field(min_length=1)]
    apart: Literal["source", "part"] | None = None  # each source or author's part alone
    statistic: Statistic
    minimum: Share
    repeats: Annotated[int, Field(ge=0)]
    blocks: bool


class Signal(Strict):
    adr: Adr
    gates: Annotated[list[Gate], Field(min_length=1)]
    statistic: Literal["point"]
    at_most: float


class Condition(Strict):
    adr: Adr
    gates: Annotated[list[Gate], Field(min_length=1)]
    text: str


class Criteria(Strict):
    version: Count
    decisions: Annotated[list[Adr], Field(min_length=1)]
    state: Literal["open", "frozen"]
    model: Model
    sets: dict[str, SetRule]
    question_types: QuestionTypes
    questions_per_client: Count
    cases_per_kind: Count  # of the errors another session plants
    limits: Limits
    nights: Nights
    budget_usd: Budget
    repetitions: Repetitions
    interval: Interval
    thresholds: dict[str, Threshold]
    signals: dict[str, Signal]
    conditions: list[Condition]

    @model_validator(mode="after")
    def frozen_is_complete(self) -> Self:
        chosen, price = self.repetitions.chosen, self.repetitions.price_per_answer_usd
        if (chosen is None) != (price is None):
            raise ValueError("chosen and price_per_answer_usd are set together")
        if price is not None and chosen != self.repetitions_for(price):
            raise ValueError(f"at {price} USD an answer the rule gives another number")
        if self.state == "frozen" and chosen is None:
            raise ValueError("frozen without the number of repetitions")
        return self

    @property
    def answers_per_repetition(self) -> int:
        """Test questions times the branches they are asked in."""
        return self._answers(later=False) + self._answers(later=True)

    def _answers(self, *, later: bool) -> int:
        rules = [rule for rule in self.sets.values() if rule.later == later]
        return sum(rule.questions * len(rule.branches) for rule in rules)

    def repetitions_for(self, price: float) -> int | None:
        """The number the average price of an answer allows; ``None``: no run may start."""
        if not (math.isfinite(price) and price > 0):
            raise ValueError("the price of an answer must be above zero")
        later = self.budget_usd.reserved_for_later
        now = self.budget_usd.test_runs - later
        fits = [
            n
            for n in self.repetitions.allowed
            if n * self._answers(later=False) * price <= now
            and n * self._answers(later=True) * price <= later
        ]
        return max(fits, default=None)

    def passes(self, name: str, *, estimate: float, low95: float | None = None) -> bool:
        """Whether a result meets a threshold; a missing or impossible value never does."""
        rule = self.thresholds[name]
        value = low95 if rule.statistic == "low95" else estimate
        return value is not None and 0 <= value <= 1 and value >= rule.minimum

    def signalled(self, name: str, *, estimate: float) -> bool:
        """Whether the maintainer has to decide; a result that is no number counts as yes."""
        return not estimate > self.signals[name].at_most


def _repeated(node: Any) -> list[str]:
    """Keys given twice in one mapping. YAML keeps the last of them and says nothing."""
    if isinstance(node, yaml.SequenceNode):
        return [key for item in node.value for key in _repeated(item)]
    if not isinstance(node, yaml.MappingNode):
        return []
    keys = [str(key.value) for key, _ in node.value]
    below = [key for _, value in node.value for key in _repeated(value)]
    return [key for key in keys if keys.count(key) > 1] + below


def load(path: Path = PATH) -> Criteria:
    text = path.read_text(encoding="utf-8")
    if repeated := _repeated(yaml.compose(text, Loader=yaml.SafeLoader)):
        raise ValueError(f"repeated keys: {sorted(set(repeated))}")
    return Criteria.model_validate(yaml.safe_load(text))
