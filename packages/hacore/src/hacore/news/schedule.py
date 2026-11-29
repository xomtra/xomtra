"""When to download the news (ADR 075 §8, §9, §10).

* The first download comes 1-24 h after the first start of the installation, so the
  admin can read the card about the channel (and turn it off) before anything is sent.
* Every UTC day a new random time in 00:30-23:30 UTC (a fixed minute would, with the
  IP address, identify the installation); started after it: 5-60 min after the start.
* After a failure again in 15 min, 1 h and 4 h, at most three times a day.
* The count mark goes with the attempts of a day until a status line of the feed
  request arrives; from then on not again that day, not even after a restart.

Pure functions over :class:`State`; the caller stores the state and sleeps.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta

WINDOW_START = time(0, 30)
WINDOW_MINUTES = 23 * 60  # 00:30 to 23:30
RETRIES = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=4))


@dataclass(frozen=True, slots=True)
class State:
    first_due: datetime  # not before (1-24 h after the first start)
    done_day: date | None = None  # UTC day whose attempts are over
    counted_day: date | None = None  # UTC day whose count mark got an answer
    failures: int = 0  # failed attempts on ``failure_day``
    failure_day: date | None = None
    retry_at: datetime | None = None
    slot_day: date | None = None  # in memory only: today's random time
    slot: datetime | None = None


def _rng() -> random.Random:
    return random.SystemRandom()


def first_state(first_start: datetime, rng: random.Random | None = None) -> State:
    rng = rng or _rng()
    return State(first_due=first_start + timedelta(seconds=rng.uniform(3600, 24 * 3600)))


def _day(now: datetime) -> date:
    return now.astimezone(UTC).date()


def next_attempt(
    state: State, now: datetime, rng: random.Random | None = None
) -> tuple[State, datetime]:
    """The state with today's slot and the time of the next attempt (or of a re-check)."""
    rng = rng or _rng()
    today = _day(now)
    if state.done_day == today:
        tomorrow = datetime.combine(today + timedelta(days=1), WINDOW_START, UTC)
        return state, max(tomorrow, state.first_due)
    if state.failure_day == today and state.retry_at is not None:
        return state, max(state.retry_at, state.first_due)
    if state.slot_day != today or state.slot is None:
        start = datetime.combine(today, WINDOW_START, UTC)
        slot = start + timedelta(seconds=rng.uniform(0, WINDOW_MINUTES * 60))
        if slot < now:
            slot = now + timedelta(seconds=rng.uniform(5 * 60, 60 * 60))
        state = replace(state, slot_day=today, slot=slot)
    assert state.slot is not None  # noqa: S101 - set above
    return state, max(state.slot, state.first_due)


def send_count_mark(state: State, now: datetime, *, enabled: bool) -> bool:
    return enabled and state.counted_day != _day(now)


def after_attempt(state: State, now: datetime, *, ok: bool, responded: bool, marked: bool) -> State:
    """The state after an attempt: ``responded`` = the feed request got a status line."""
    today = _day(now)
    if marked and responded:
        state = replace(state, counted_day=today)
    if ok:
        return replace(state, done_day=today, failures=0, failure_day=None, retry_at=None)
    failures = state.failures + 1 if state.failure_day == today else 1
    if failures > len(RETRIES):
        return replace(state, done_day=today, failures=failures, failure_day=today, retry_at=None)
    return replace(
        state, failures=failures, failure_day=today, retry_at=now + RETRIES[failures - 1]
    )
