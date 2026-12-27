"""History of the nightly analysis and the reference of its counts (ADR 165 part C).

Every **finished** run leaves one row per layer, with its counts before the limit of
stored findings and the null distribution it judged by; no entity names. A run without
enough data leaves no row: it is not a zero.

From the history :func:`judge` keeps a **reference**, the usual number of accepted
findings, and marks a run that accepted at most a tenth of it as suspect. The state is
stored on its own after every run, so neither :data:`HISTORY_DAYS` nor a long outage
loses it. The admin GUI warns about a suspect run; a suspect zero keeps the earlier
findings for a while (:func:`holds`).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from statistics import median
from typing import Any

import duckdb

from hacore.lake import LAKE_ALIAS
from hacore.significance import Null

SCHEMA = "catalog"
HISTORY = "analysis_history"
GUARD = "analysis_guard"

HISTORY_DAYS = 90
REFERENCE_RUNS = 7  # the reference is the median of at most this many runs
FULL_RUNS = 3  # runs with findings a full reference needs
MIN_REFERENCE = 10  # below it a zero is common and nothing is suspect
DROP_SHARE = 0.1  # a run with at most this share of the reference is suspect
# After a suspect zero the earlier findings stay for at most a week (point 9). Readers hide
# them to the minute (:func:`in_time`), whatever the later runs do; the runs remove them
# from half a day before that on, so a night a few minutes early counts.
KEEP = timedelta(days=7)
HOLD = KEEP - timedelta(hours=12)

FULL = "full"
PROVISIONAL = "provisional"  # fewer than FULL_RUNS runs with findings
PREVIOUS = "previous"  # of another version, window or thresholds

# Version of the calculation of every type of finding. Raise it with a change of the
# calculation that moves the counts: the reference then starts again.
CALCULATION = {"correlation": 1, "anomaly": 1, "change_point": 1}

# Separate series of runs (:func:`slot_of`): the longest window, also when the memory
# budget changes it, and each shorter one configured next to it.
MAIN = "main"
CONFIGURED = "configured"
ALL_LAYERS = 0

HISTORY_COLUMNS = """
    finding_type VARCHAR NOT NULL,
    slot VARCHAR NOT NULL,
    layer INTEGER NOT NULL,
    run_at TIMESTAMPTZ NOT NULL,
    window_days INTEGER NOT NULL,
    basis VARCHAR NOT NULL,
    series INTEGER,
    tested BIGINT,
    accepted INTEGER NOT NULL,
    min_q DOUBLE,
    null_size BIGINT,
    null_threshold DOUBLE,
    null_xi DOUBLE,
    null_sigma DOUBLE,
    null_max DOUBLE,
    null_tenth DOUBLE,
    reference DOUBLE,
    suspect BOOLEAN NOT NULL,
    counted BOOLEAN NOT NULL
"""
GUARD_COLUMNS = """
    finding_type VARCHAR NOT NULL,
    slot VARCHAR NOT NULL,
    layer INTEGER NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    reference DOUBLE,
    kind VARCHAR,
    basis VARCHAR,
    suspect_since TIMESTAMPTZ,
    last_found_at TIMESTAMPTZ,
    counts_from TIMESTAMPTZ
"""


@dataclass(frozen=True, slots=True)
class Layer:
    """One layer of a run; ``layer`` 0 is the whole run."""

    accepted: int
    layer: int = ALL_LAYERS
    tested: int | None = None
    min_q: float | None = None
    null_size: int | None = None
    null_threshold: float | None = None
    null_xi: float | None = None
    null_sigma: float | None = None
    null_max: float | None = None
    null_tenth: float | None = None

    @classmethod
    def judged_by(
        cls, null: Null, *, accepted: int, tested: int, min_q: float | None = None
    ) -> Layer:
        n = null.size
        return cls(
            accepted=accepted,
            tested=tested,
            min_q=min_q,
            null_size=n,
            null_threshold=float(null.threshold),
            null_xi=float(null.xi),
            null_sigma=float(null.sigma),
            null_max=float(null.values[-1]) if n else None,
            null_tenth=float(null.values[-10]) if n >= 10 else None,
        )


@dataclass(frozen=True, slots=True)
class Past:
    """An earlier run that counts for the reference."""

    run_at: datetime
    basis: str
    accepted: int


@dataclass(frozen=True, slots=True)
class State:
    reference: float | None = None
    kind: str | None = None
    basis: str | None = None  # version, window and thresholds the reference comes from
    suspect_since: datetime | None = None
    last_found_at: datetime | None = None  # the last run that accepted anything
    counts_from: datetime | None = None  # earlier runs do not count (acknowledged change)


@dataclass(frozen=True, slots=True)
class Acknowledgement:
    """The run whose count an administrator confirmed in the admin GUI."""

    finding_type: str
    slot: str
    layer: int
    run_at: datetime


@dataclass(frozen=True, slots=True)
class Verdict:
    state: State
    suspect: bool
    counted: bool  # the run enters the reference
    reference: float | None  # what the run was compared with


def _refresh(state: State, past: Sequence[Past], basis: str, now: datetime) -> State:
    """The reference from the runs that count, oldest first."""
    oldest = now - timedelta(days=HISTORY_DAYS)
    own = [
        p.accepted
        for p in past
        if p.basis == basis
        and p.run_at > oldest
        and (state.counts_from is None or p.run_at >= state.counts_from)
    ][-REFERENCE_RUNS:]
    found = sum(n > 0 for n in own)
    if found >= FULL_RUNS:
        return replace(state, reference=float(median(own)), kind=FULL, basis=basis)
    if state.reference is not None and state.basis != basis:
        return replace(state, kind=PREVIOUS)
    if found and state.kind != FULL:
        return replace(state, reference=float(median(own)), kind=PROVISIONAL, basis=basis)
    if state.kind == PREVIOUS:  # back on the basis the reference comes from
        return replace(state, kind=PROVISIONAL)
    return state


def judge(
    state: State, past: Sequence[Past], *, basis: str, accepted: int, now: datetime
) -> Verdict:
    """Compares a finished run with the reference and moves the state on.

    A suspect run never changes the reference, so the state stays suspect until a run
    accepts more than a tenth of it (or an administrator acknowledges the change,
    :func:`acknowledge`). Zeros before the first run with findings start no reference.
    """
    state = _refresh(state, past, basis, now)
    reference = state.reference
    suspect = (
        reference is not None and reference >= MIN_REFERENCE and accepted <= DROP_SHARE * reference
    )
    counted = not suspect and (accepted > 0 or reference is not None)
    state = replace(
        state,
        suspect_since=(state.suspect_since or now) if suspect else None,
        last_found_at=now if accepted else state.last_found_at,
    )
    if counted:
        state = _refresh(state, [*past, Past(now, basis, accepted)], basis, now)
    return Verdict(state, suspect, counted, reference)


def acknowledge(state: State, *, basis: str, accepted: int, run_at: datetime) -> State:
    """The administrator accepts the count of the run at ``run_at`` as the new normal:
    it becomes the reference, or, when it was zero, the next run with findings does."""
    return State(
        reference=float(accepted) if accepted else None,
        kind=PROVISIONAL if accepted else None,
        basis=basis if accepted else None,
        last_found_at=state.last_found_at,
        counts_from=run_at,
    )


def slot_of(window_days: int, windows: Iterable[int]) -> str:
    """The series of a window among those of the night. The shorter ones are counted from
    the shortest, so they keep their series when the length of a window changes."""
    windows = set(windows)
    if window_days == max(windows):
        return MAIN
    return f"{CONFIGURED}-{sum(w <= window_days for w in windows)}"


def basis_of(finding_type: str, window_days: int, thresholds: Mapping[str, Any]) -> str:
    """What must stay the same for two runs to be compared, as canonical JSON."""
    return json.dumps(
        {"v": CALCULATION[finding_type], "window": window_days, **thresholds},
        sort_keys=True,
        separators=(",", ":"),
    )


def ensure_schema(con: duckdb.DuckDBPyConnection, alias: str) -> None:
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {alias}.{SCHEMA}")
    con.execute(f"CREATE TABLE IF NOT EXISTS {alias}.{SCHEMA}.{HISTORY} ({HISTORY_COLUMNS})")
    con.execute(f"CREATE TABLE IF NOT EXISTS {alias}.{SCHEMA}.{GUARD} ({GUARD_COLUMNS})")


def load_state(
    con: duckdb.DuckDBPyConnection, finding_type: str, slot: str, layer: int, alias: str
) -> State:
    row = con.execute(
        "SELECT reference, kind, basis, suspect_since, last_found_at, counts_from "
        f"FROM {alias}.{SCHEMA}.{GUARD} "
        "WHERE finding_type = ? AND slot = ? AND layer = ? ORDER BY updated_at DESC LIMIT 1",
        [finding_type, slot, layer],
    ).fetchone()
    return State(*row) if row else State()


def _load_past(
    con: duckdb.DuckDBPyConnection, finding_type: str, slot: str, layer: int, alias: str
) -> list[Past]:
    rows = con.execute(
        f"SELECT run_at, basis, accepted FROM {alias}.{SCHEMA}.{HISTORY} "
        "WHERE finding_type = ? AND slot = ? AND layer = ? AND counted ORDER BY run_at",
        [finding_type, slot, layer],
    ).fetchall()
    return [Past(*r) for r in rows]


def _insert(con: duckdb.DuckDBPyConnection, table: str, row: Mapping[str, Any]) -> None:
    con.execute(
        f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        list(row.values()),
    )


def _store_state(
    con: duckdb.DuckDBPyConnection, guard: str, key: Mapping[str, Any], state: State, now: datetime
) -> None:
    con.execute(
        f"DELETE FROM {guard} WHERE finding_type = ? AND slot = ? AND layer = ?",
        [key["finding_type"], key["slot"], key["layer"]],
    )
    _insert(con, guard, {**key, "updated_at": now, **asdict(state)})


def apply_acknowledgements(
    con: duckdb.DuckDBPyConnection,
    acknowledged: Iterable[Acknowledgement],
    *,
    now: datetime,
    alias: str = LAKE_ALIAS,
) -> int:
    """Applies what an administrator confirmed since the last run, before the next one.

    The version and the count come from the stored run, so only a suspect run of this lake
    can be confirmed. Applied once: ``counts_from`` remembers it.
    """
    ensure_schema(con, alias)
    applied = 0
    for a in acknowledged:
        state = load_state(con, a.finding_type, a.slot, a.layer, alias)
        if state.counts_from is not None and state.counts_from >= a.run_at:
            continue
        run = con.execute(
            f"SELECT basis, accepted FROM {alias}.{SCHEMA}.{HISTORY} WHERE finding_type = ? "
            "AND slot = ? AND layer = ? AND run_at = ? AND suspect",
            [a.finding_type, a.slot, a.layer, a.run_at],
        ).fetchone()
        if run is None:
            continue
        key = {"finding_type": a.finding_type, "slot": a.slot, "layer": a.layer}
        state = acknowledge(state, basis=run[0], accepted=run[1], run_at=a.run_at)
        con.execute("BEGIN TRANSACTION")
        try:
            _store_state(con, f"{alias}.{SCHEMA}.{GUARD}", key, state, now)
            con.execute("COMMIT")
        except Exception:
            with suppress(duckdb.Error):  # a refused COMMIT ended the transaction already
                con.execute("ROLLBACK")
            raise
        applied += 1
    return applied


def in_time(at: str = "now()", table: str = "") -> str:
    """SQL condition of the findings a reader may show at the time ``at``: all but those
    kept for longer than :data:`KEEP`."""
    t = f"{table}." if table else ""
    return (
        f"(NOT coalesce({t}stale, FALSE) OR "
        f"coalesce({t}last_confirmed_at > {at} - INTERVAL {KEEP.days * 24} HOUR, FALSE))"
    )


def holds(
    con: duckdb.DuckDBPyConnection,
    layer: Layer,
    *,
    finding_type: str,
    window_days: int,
    thresholds: Mapping[str, Any],
    now: datetime,
    alias: str,
    slot: str = MAIN,
    **_: Any,
) -> bool:
    """Whether a finished run keeps the earlier findings: it accepted nothing although a
    full reference of the same version, window and thresholds says it should."""
    if layer.accepted:
        return False
    ensure_schema(con, alias)
    verdict = judge(
        load_state(con, finding_type, slot, layer.layer, alias),
        _load_past(con, finding_type, slot, layer.layer, alias),
        basis=basis_of(finding_type, window_days, thresholds),
        accepted=layer.accepted,
        now=now,
    )
    return verdict.suspect and verdict.state.kind == FULL


def record(
    con: duckdb.DuckDBPyConnection,
    layers: Iterable[Layer],
    *,
    finding_type: str,
    window_days: int,
    thresholds: Mapping[str, Any],
    now: datetime,
    alias: str,
    series: int | None = None,
    slot: str = MAIN,
) -> dict[int, Verdict]:
    """Stores a finished run, one row per layer, and the state after it."""
    ensure_schema(con, alias)
    basis = basis_of(finding_type, window_days, thresholds)
    history, guard = f"{alias}.{SCHEMA}.{HISTORY}", f"{alias}.{SCHEMA}.{GUARD}"
    verdicts: dict[int, Verdict] = {}
    con.execute("BEGIN TRANSACTION")
    try:
        for x in layers:
            verdict = judge(
                load_state(con, finding_type, slot, x.layer, alias),
                _load_past(con, finding_type, slot, x.layer, alias),
                basis=basis,
                accepted=x.accepted,
                now=now,
            )
            verdicts[x.layer] = verdict
            key = {"finding_type": finding_type, "slot": slot, "layer": x.layer}
            run = {
                **key,
                **asdict(x),
                "run_at": now,
                "window_days": window_days,
                "basis": basis,
                "series": series,
                "reference": verdict.reference,
                "suspect": verdict.suspect,
                "counted": verdict.counted,
            }
            _insert(con, history, run)
            _store_state(con, guard, key, verdict.state, now)
        con.execute(f"DELETE FROM {history} WHERE run_at <= ?", [now - timedelta(HISTORY_DAYS)])
        con.execute("COMMIT")
    except Exception:
        with suppress(duckdb.Error):  # a refused COMMIT ended the transaction already
            con.execute("ROLLBACK")
        raise
    return verdicts
