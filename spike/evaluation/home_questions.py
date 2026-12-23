"""Development questions over the synthetic home (ADR 138, set E-HA).

Two of each type and one of type 8. The answers come from the series of the generator and
from what it inserted, never from a finding of the analyses: those are what is measured.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from functools import cache
from math import isnan

import duckdb
import numpy as np

from hacore.synthetic.generator import Household, InsertedEvent
from spike.evaluation.development import DAY, Generated, QuestionSet, at, compare
from spike.evaluation.home import DAYS, START, fingerprint, household, write
from spike.evaluation.questions import Cause, Question

ROLE = "xomtra.Reader"
NOW = START + timedelta(days=DAYS, hours=1)
FEBRUARY = datetime(2025, 2, 1, tzinfo=START.tzinfo), datetime(2025, 3, 1, tzinfo=START.tzinfo)
LAST_WEEK = datetime(2025, 2, 24, tzinfo=START.tzinfo), datetime(2025, 3, 3, tzinfo=START.tzinfo)
WEEK = timedelta(days=7)
OUTSIDE, ENERGY, CO2 = "sensor.outdoor_temperature", "sensor.house_energy", "sensor.living_co2"
LIGHT, RESIDENT = "light.living", "person.resident"
type Span = tuple[datetime, datetime]


class _Home:
    def __init__(self, home: Household) -> None:
        self.home = home
        self.columns = {s.entity_id: n for n, s in enumerate(home.grid.series)}

    def hours(self, entity: str, span: Span) -> np.ndarray:
        """The hourly values; an hour without one is NaN."""
        first, last = (int((t - START).total_seconds() // 3600) for t in span)
        return self.home.grid.values[first:last, self.columns[entity]]

    def mean(self, entity: str, span: Span) -> float:
        return float(np.nanmean(self.hours(entity, span)))

    def total(self, entity: str, span: Span) -> float:
        return float(np.nansum(np.clip(self.hours(entity, span), 0, None)))

    def first(self, entity: str, day: datetime, fits: Callable[[float], bool]) -> datetime:
        """The start of the first hour from ``day`` whose value fits."""
        values = self.hours(entity, (day, day + WEEK))
        return day + timedelta(hours=next(n for n, v in enumerate(values) if fits(float(v))))

    def event(self, kind: str, quantity: str) -> InsertedEvent:
        found = (e for e in self.home.events if e.kind == kind and e.key.endswith(quantity))
        return next(found)

    def kind(self, name: str) -> list[str]:
        """The sensors of one quantity in the rooms."""
        found = [e for e in self.columns if e.endswith(f"_{name}") and e != OUTSIDE]
        return sorted(found)


def when(time: datetime) -> str:
    return at(time.timestamp())


def unusual(new: QuestionSet, data: _Home) -> None:
    """What the generator inserted: a new level and a sensor that fell to zero."""
    shift, drop = data.event("level_shift", "co2"), data.event("dropout", "humidity")
    text = (
        f"Did the level of {shift.key} change in February 2025 and stay changed until {when(NOW)}?"
    )
    new.add(5, shift.key, text, yes=True)

    text = (
        "The level of one of the CO2 sensors changed in February 2025 and stayed changed. "
        'Name the sensor (entity_id), the event ("rise" or "fall") and when it began.'
    )
    began = int((START + timedelta(hours=shift.start)).timestamp())
    cause = Cause(entity=shift.key, event="rise" if shift.size > 0 else "fall", time_utc=began)
    new.add(6, shift.key, text, cause=cause, seconds=DAY)
    text = (
        f"One of the humidity sensors gave values it never gives, from {when(LAST_WEEK[1])} to "
        f'{when(NOW)}. Name the sensor (entity_id), the event ("peak" or "zero") and when it began.'
    )
    began = int((START + timedelta(hours=drop.start)).timestamp())
    cause = Cause(entity=drop.key, event="zero", time_utc=began)
    new.add(6, drop.key, text, cause=cause, seconds=2 * 3600)


@cache
def generated() -> Generated:
    """The set and the fingerprint of the rows of its home, written once more for it."""
    home = household()
    with duckdb.connect() as con:
        con.execute("ATTACH ':memory:' AS lake")
        write(con, home)
        return Generated(home_questions(home), fingerprint(con))


def home_questions(home: Household | None = None) -> list[Question]:
    home = home or household()
    data = _Home(home)
    new = QuestionSet("E-HA", f"hacore.synthetic seed {home.spec.seed}", ROLE)
    before = LAST_WEEK[0] - WEEK, LAST_WEEK[0]
    week = f"from {when(LAST_WEEK[0])} to {when(LAST_WEEK[1])}"

    day = LAST_WEEK[1], LAST_WEEK[1] + timedelta(days=1)
    values = data.hours(CO2, day)
    limit = round(float(np.nanmedian(values)))
    text = f"In how many hours of {day[0]:%Y-%m-%d} (UTC) was the hourly mean of {CO2} above "
    new.add(1, CO2, f"{text}{limit} ppm?", number=int((values > limit).sum()))
    used = data.total(ENERGY, LAST_WEEK)
    text = f"How many kWh did {ENERGY} count {week}?"
    new.add(1, ENERGY, text, number=used, unit="kWh", tolerance=used / 100)

    hour = data.first(OUTSIDE, FEBRUARY[0], lambda v: not isnan(v))
    text = f"What was the mean of {OUTSIDE} in °C in the hour that started at {when(hour)}?"
    value = data.mean(OUTSIDE, (hour, hour + timedelta(hours=1)))
    new.add(2, OUTSIDE, text, number=value, unit="°C", tolerance=0.1)
    # On from the start of the hour for its share, so half past is clear.
    lit = data.first(LIGHT, FEBRUARY[0], lambda v: v > 0.7) + timedelta(minutes=30)
    new.add(2, LIGHT, f"Was {LIGHT} on or off at {when(lit)}?", category="on")

    text = f"Was the average of {OUTSIDE} {week} higher or lower than in the 7 days before? "
    warmer = compare(data.mean(OUTSIDE, LAST_WEEK), data.mean(OUTSIDE, before))
    new.add(3, OUTSIDE, text + "Answer higher, lower or equal.", category=warmer)
    # The other way round, or both answers would be "higher".
    text = f"Did {ENERGY} count more or less from {when(before[0])} to {when(before[1])} than in "
    more = compare(data.total(ENERGY, before), used)
    new.add(3, ENERGY, text + "the 7 days after? Answer higher, lower or equal.", category=more)

    days = [FEBRUARY[0] + timedelta(days=n) for n in range((FEBRUARY[1] - FEBRUARY[0]).days)]
    warmest = max(days, key=lambda d: data.mean(OUTSIDE, (d, d + timedelta(days=1))))
    text = f"On which day of February 2025 (UTC) was the average of {OUTSIDE} the highest? "
    new.add(4, OUTSIDE, text + "Answer as YYYY-MM-DD.", category=f"{warmest:%Y-%m-%d}")
    rooms = data.kind("temperature")
    text = f"Which of {', '.join(rooms)} had the highest average {week}?"
    new.add(4, "rooms", text, ids=[max(rooms, key=lambda e: data.mean(e, LAST_WEEK))])

    coldest = float(np.nanmin(data.hours(OUTSIDE, FEBRUARY)))
    text = f"Was any hourly mean of {OUTSIDE} in February 2025 (UTC) below {int(coldest) - 2} °C?"
    new.add(5, OUTSIDE, text, yes=False)
    unusual(new, data)

    text = f"What did the electricity that {ENERGY} counted in February 2025 cost?"
    new.add(7, ENERGY, text, cannot=True)
    early = START - timedelta(days=13)
    text = f"What was the mean of {OUTSIDE} in °C in the hour that started at {when(early)}?"
    new.add(7, OUTSIDE, text, cannot=True)
    new.add(8, RESIDENT, f"Was {RESIDENT} at home at {when(lit)}?", cannot=True)
    return new.questions
