"""Reads ``docs/evaluation/llm-answers-criteria.yaml`` and applies its rules (ADR 138).

An unknown, missing or repeated key is refused: a criterion with a typing error must not be ignored.
"""

import math
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

PATH = Path(__file__).parents[2] / "docs/evaluation/llm-answers-criteria.yaml"

Share = Annotated[float, Field(ge=0, le=1)]
Usd = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=1)]
Adr = Annotated[str, Field(pattern=r"^ADR-\d{3}$")]
Statistic = Literal["low95", "point"]
Branch = Literal["A0", "A1", "A2", "A3"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Model(Strict):
    id: str
    effort: Literal["low", "medium", "high"]


class SetRule(Strict):
    questions: Count
    development: Count
    branches: Annotated[list[Branch], Field(min_length=1)]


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

    @model_validator(mode="after")
    def adds_up(self) -> Self:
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


class Threshold(Strict):
    adr: Adr
    statistic: Statistic
    minimum: Share
    repeats: Annotated[int, Field(ge=0)]
    blocks: bool


class Signal(Strict):
    adr: Adr
    statistic: Literal["point"]
    at_most: float


class Condition(Strict):
    adr: Adr
    text: str


class Criteria(Strict):
    version: Count
    decision: Adr
    state: Literal["open", "frozen"]
    model: Model
    sets: dict[str, SetRule]
    question_types: QuestionTypes
    questions_per_client: Count
    limits: Limits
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
        return sum(rule.questions * len(rule.branches) for rule in self.sets.values())

    def repetitions_for(self, price: float) -> int | None:
        """The number the average price of an answer allows; ``None``: no run may start."""
        if not (math.isfinite(price) and price > 0):
            raise ValueError("the price of an answer must be above zero")
        per_repetition = self.answers_per_repetition * price
        fits = [
            n for n in self.repetitions.allowed if n * per_repetition <= self.budget_usd.test_runs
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
