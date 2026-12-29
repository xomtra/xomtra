"""The history of the analysis runs and the reference of their counts (ADR 165 part C)."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from hacore import run_history as rh
from hacore.lake import LAKE_ALIAS

T0 = datetime(2026, 1, 1, 3, 15, tzinfo=UTC)
type Runs = list[tuple[int, str, int]]  # day, version, accepted


def runs(*parts: tuple[int, int], version: str = "1", start: int = 0) -> Runs:
    """``(accepted, nights)`` one after another."""
    counts = [n for n, nights in parts for _ in range(nights)]
    return [(start + d, version, n) for d, n in enumerate(counts)]


def follow(nights: Runs, acknowledged: Collection[int] = ()) -> list[rh.Verdict]:
    """The verdict of every run; the administrator acknowledges the days given after
    their run."""
    state, past, out = rh.State(), [], []
    for day, version, accepted in nights:
        now = T0 + timedelta(days=day)
        verdict = rh.judge(state, past, basis=version, accepted=accepted, now=now)
        state = verdict.state
        out.append(verdict)
        # Only the 90 days that are stored.
        past = [p for p in past if p.run_at > now - timedelta(days=rh.HISTORY_DAYS)]
        if verdict.counted:
            past.append(rh.Past(now, version, accepted))
        if day in acknowledged:
            state = rh.acknowledge(state, basis=version, accepted=accepted, run_at=now)
    return out


def suspect(verdicts: list[rh.Verdict]) -> list[bool]:
    return [v.suspect for v in verdicts]


@pytest.mark.parametrize("nights", [1, 7, 100, 200])
@pytest.mark.parametrize("accepted", [0, 90, 100])
def test_a_drop_stays_suspect_until_the_count_returns(nights: int, accepted: int) -> None:
    out = follow(runs((1000, 10), (accepted, nights), (101, 1)))
    assert suspect(out) == [False] * 10 + [True] * nights + [False]
    assert {v.reference for v in out[10:]} == {1000.0}
    assert out[-2].state.suspect_since == T0 + timedelta(days=10)
    assert out[-1].state.suspect_since is None


def test_zeros_and_drops_in_turn_do_not_end_it() -> None:
    out = follow(runs((1000, 10), (0, 3), (80, 3), (0, 3), (100, 2), (101, 1)))
    assert suspect(out)[10:] == [True] * 11 + [False]


@pytest.mark.parametrize("before", [1, 2])
def test_one_or_two_runs_give_a_provisional_reference(before: int) -> None:
    out = follow(runs((500, before), (0, 4)))
    assert suspect(out)[before:] == [True] * 4
    assert out[-1].state.kind == rh.PROVISIONAL


def test_the_median_of_the_last_seven_runs() -> None:
    out = follow(runs((10, 20), (1000, 4), (20, 1)))
    assert out[-1].state.reference == 1000
    assert out[-1].state.kind == rh.FULL
    assert out[-1].suspect


def test_nothing_is_suspect_without_a_reference_of_ten() -> None:
    assert not any(suspect(follow(runs((0, 60)))))
    assert not any(suspect(follow(runs((9, 10), (0, 20)))))
    assert suspect(follow(runs((10, 10), (0, 1))))[-1]


def test_a_new_version_is_compared_with_the_previous_one() -> None:
    first = runs((1000, 10))
    out = follow(first + runs((0, 100), version="2", start=10))
    assert all(suspect(out)[10:])
    assert out[-1].state.kind == rh.PREVIOUS

    out = follow(first + runs((900, 3), version="2", start=10))
    assert not any(suspect(out))
    assert (out[-1].state.kind, out[-1].state.reference) == (rh.FULL, 900)

    # The suspect runs of the new version do not enter its reference.
    out = follow(first + runs((0, 5), (800, 3), (0, 1), version="2", start=10))
    assert suspect(out)[10:] == [True] * 5 + [False] * 3 + [True]
    assert (out[-1].state.kind, out[-1].reference) == (rh.FULL, 800)


def test_acknowledged_drop_is_the_new_reference() -> None:
    out = follow(runs((1000, 10), (90, 5), (0, 100)), acknowledged=[14])
    assert suspect(out) == [False] * 10 + [True] * 105
    assert out[-1].reference == 90  # also after the history was deleted

    out = follow([*runs((1000, 10), (90, 5)), (15, "2", 0)], acknowledged=[14])
    assert (out[-1].suspect, out[-1].reference) == (True, 90)


def test_acknowledged_zero_starts_the_reference_again() -> None:
    out = follow(runs((1000, 10), (0, 101), (300, 1), (0, 1)), acknowledged=[10])
    assert suspect(out) == [False] * 10 + [True] + [False] * 101 + [True]
    assert out[-1].reference == 300


@pytest.mark.parametrize("before", [[(0, "1", 500)], runs((1000, 10))])
def test_the_reference_survives_an_outage_longer_than_the_history(before: Runs) -> None:
    out = follow([*before, (before[-1][0] + 95, "1", 0)])
    assert out[-1].suspect


def record(con: duckdb.DuckDBPyConnection, day: int, accepted: int, **kw: object) -> rh.Verdict:
    args: dict[str, object] = {
        "finding_type": "correlation",
        "window_days": 365,
        "thresholds": {"max_q": 0.01},
        "now": T0 + timedelta(days=day),
        "alias": LAKE_ALIAS,
        "series": 400,
    }
    layer = rh.Layer(accepted, tested=80_000, min_q=1e-5, null_size=400_000)
    return rh.record(con, [layer], **(args | kw))[rh.ALL_LAYERS]  # type: ignore[arg-type]


def test_stored_runs_and_state(lake: duckdb.DuckDBPyConnection) -> None:
    for day in range(4):
        assert not record(lake, day, 1000).suspect
    assert record(lake, 4, 0).suspect
    assert record(lake, 5, 0).state.suspect_since == T0 + timedelta(days=4)
    # Another window next to it, another type and a layer are judged on their own.
    assert not record(lake, 5, 0, slot=rh.CONFIGURED, window_days=30).suspect
    assert not record(lake, 5, 0, finding_type="anomaly").suspect
    # A shorter window chosen by the memory budget is compared with the longer one.
    shorter = record(lake, 6, 0, window_days=180)
    assert (shorter.suspect, shorter.state.kind) == (True, rh.PREVIOUS)
    state = rh.load_state(lake, "correlation", rh.MAIN, rh.ALL_LAYERS, LAKE_ALIAS)
    assert state.reference == 1000
    assert state.last_found_at == T0 + timedelta(days=3)

    # Ninety days later the rows are gone and the reference is not.
    assert record(lake, 120, 0).suspect
    rows = lake.execute(f"SELECT count(*) FROM {LAKE_ALIAS}.catalog.analysis_history").fetchone()
    assert rows == (1,)


def test_a_failed_write_changes_nothing(lake: duckdb.DuckDBPyConnection) -> None:
    record(lake, 0, 1000)
    with pytest.raises(duckdb.Error):
        rh.record(
            lake,
            [rh.Layer(5), rh.Layer(2**40, layer=1)],  # does not fit the column
            finding_type="correlation",
            window_days=365,
            thresholds={},
            now=T0 + timedelta(days=1),
            alias=LAKE_ALIAS,
        )
    rows = lake.execute(f"SELECT accepted FROM {LAKE_ALIAS}.catalog.analysis_history").fetchall()
    assert rows == [(1000,)]
    guard = f"SELECT layer, updated_at FROM {LAKE_ALIAS}.catalog.analysis_guard"
    assert lake.execute(guard).fetchall() == [(rh.ALL_LAYERS, T0)]


def test_an_acknowledgement_is_applied_once_and_only_to_a_suspect_run(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    for day in range(5):
        record(lake, day, 1000)
    record(lake, 5, 0)

    def ack(day: int, finding_type: str = "correlation") -> int:
        a = rh.Acknowledgement(finding_type, rh.MAIN, rh.ALL_LAYERS, T0 + timedelta(days=day))
        return rh.apply_acknowledgements(lake, [a], now=T0 + timedelta(days=6), alias=LAKE_ALIAS)

    # A normal run, an unknown run and another type change nothing.
    assert [ack(4), ack(9), ack(5, "anomaly")] == [0, 0, 0]
    assert ack(5) == 1
    state = rh.load_state(lake, "correlation", rh.MAIN, rh.ALL_LAYERS, LAKE_ALIAS)
    assert (state.reference, state.suspect_since) == (None, None)
    # Zeros until the first findings are no drop, and an old confirmation does not return.
    assert not record(lake, 6, 0).suspect
    record(lake, 7, 40)
    assert ack(5) == 0
    assert record(lake, 8, 0).suspect


def test_the_reference_comes_back_from_the_history_without_its_state(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    for day in range(5):
        record(lake, day, 1000)
    lake.execute(f"DELETE FROM {LAKE_ALIAS}.catalog.analysis_guard")
    assert record(lake, 5, 0).suspect


def test_every_shorter_window_has_its_own_series() -> None:
    nights = [[365, 90, 30], [180, 90, 30], [365, 120, 30], [90, 30], [30]]
    assert [[rh.slot_of(w, night) for w in night] for night in nights] == [
        ["main", "configured-2", "configured-1"],
        ["main", "configured-2", "configured-1"],  # the memory budget shortened the longest
        ["main", "configured-2", "configured-1"],  # another length, compared with before
        ["main", "configured-1"],
        ["main"],
    ]


def test_only_a_zero_against_a_full_reference_keeps_the_findings(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    def holds(day: int, accepted: int, max_q: float = 0.01) -> bool:
        now = T0 + timedelta(days=day)
        return rh.holds(
            lake,
            rh.Layer(accepted),
            finding_type="correlation",
            window_days=365,
            thresholds={"max_q": max_q},
            now=now,
            alias=LAKE_ALIAS,
        )

    assert not holds(0, 0)  # the first run
    for day in range(2):
        record(lake, day, 1000)
    assert not holds(2, 0)  # two runs are a provisional reference: a warning only
    for day in range(2, 8):
        record(lake, day, 1000)
    before = rh.load_state(lake, "correlation", rh.MAIN, rh.ALL_LAYERS, LAKE_ALIAS)
    assert holds(8, 0)
    assert not holds(8, 1)  # a drop: the new findings are written
    assert not holds(8, 0, max_q=0.05)  # other thresholds: the reference is of the previous ones
    # Asking changes nothing.
    assert rh.load_state(lake, "correlation", rh.MAIN, rh.ALL_LAYERS, LAKE_ALIAS) == before

    record(lake, 8, 0)
    assert holds(9, 0)
    state = rh.load_state(lake, "correlation", rh.MAIN, rh.ALL_LAYERS, LAKE_ALIAS)
    assert state.suspect_since is not None
    zero = rh.Acknowledgement("correlation", rh.MAIN, rh.ALL_LAYERS, T0 + timedelta(days=8))
    assert rh.apply_acknowledgements(lake, [zero], now=T0 + timedelta(days=9), alias=LAKE_ALIAS)
    assert not holds(9, 0)  # an administrator confirmed the zero
