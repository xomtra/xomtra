"""Analysis settings an admin may change at run time (ADR 060, ADR 113).

The ingest reads its settings from the environment (``XOMTRA_*``). The operational
settings below (window, on/off, how many findings, display, retention) can also be
stored in the database by the admin GUI; the statistical parameters of the methods
cannot (ADR 113: fixed core, ADR 090); a stored value
wins over the environment, which wins over the default. ``SPECS`` is the one list of
those keys with their bounds: the admin GUI validates with it, the ingest applies the
stored values through its own settings model (a test keeps both in step).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

type Kind = Literal["float", "int", "bool", "choice"]
type Value = float | int | bool | str


@dataclass(frozen=True, slots=True)
class Spec:
    key: str
    kind: Kind
    default: Value
    group: str
    label: str
    help: str = ""
    lo: float | None = None
    hi: float | None = None
    lo_open: bool = False  # lo itself is not allowed
    hi_open: bool = False
    choices: tuple[str, ...] = ()

    @property
    def env(self) -> str:
        return f"XOMTRA_{self.key.upper()}"

    def bounds(self) -> str:
        if self.kind == "choice":
            return " | ".join(self.choices)
        if self.kind == "bool":
            return "on | off"
        lo = "" if self.lo is None else f"{'(' if self.lo_open else '['}{self.lo:g}"
        hi = "" if self.hi is None else f"{self.hi:g}{')' if self.hi_open else ']'}"
        if self.lo is not None and self.hi is not None:
            return f"{lo}, {hi}"
        if self.lo is not None:
            return f"{'>' if self.lo_open else '>='} {self.lo:g}"
        return f"{'<' if self.hi_open else '<='} {self.hi:g}" if self.hi is not None else ""

    def parse(self, raw: Any) -> Value:
        """The value of ``raw`` (form text or stored JSON); ValueError if invalid."""
        if self.kind == "bool":
            if isinstance(raw, bool):
                return raw
            text = str(raw).strip().lower()
            if text in {"1", "true", "on", "yes"}:
                return True
            if text in {"0", "false", "off", "no"}:
                return False
            raise ValueError(f"{self.key}: expected on or off")
        if self.kind == "choice":
            text = str(raw).strip()
            if text not in self.choices:
                raise ValueError(f"{self.key}: expected one of {', '.join(self.choices)}")
            return text
        try:
            number = float(str(raw).strip().replace(",", "."))
        except ValueError:
            raise ValueError(f"{self.key}: not a number") from None
        if not math.isfinite(number):
            raise ValueError(f"{self.key}: not a finite number")
        if self.kind == "int":
            if number != int(number):
                raise ValueError(f"{self.key}: expected a whole number")
            number = int(number)
        if self.lo is not None and (number < self.lo or (self.lo_open and number == self.lo)):
            raise ValueError(f"{self.key}: out of range {self.bounds()}")
        if self.hi is not None and (number > self.hi or (self.hi_open and number == self.hi)):
            raise ValueError(f"{self.key}: out of range {self.bounds()}")
        return number


CORR = "Correlations"
ANOM = "Anomalies"
CHANGE = "Change points"

SPECS: tuple[Spec, ...] = (
    Spec("correlation_top", "int", 100, CORR, "Findings kept per window", lo=1, hi=1000),
    Spec(
        "analysis_window",
        "choice",
        "auto",
        CORR,
        "Analysis window (days)",
        "auto = the longest window the memory budget allows (ADR 078); a number of days "
        "is used as it is, even above the budget.",
        choices=("auto", "30", "60", "90", "120", "180", "270", "365"),
    ),
    Spec(
        "correlation_structure_display",
        "choice",
        "hide",
        CORR,
        "Indirect and common-factor relations",
        "hide = like the other flags; lower = shown after the findings without flags; "
        "show = among them.",
        choices=("hide", "lower", "show"),
    ),
    Spec("anomalies_enabled", "bool", True, ANOM, "Anomalies and change points"),
    Spec("anomaly_top", "int", 100, ANOM, "Findings kept", lo=1, hi=1000),
)
# Statistical parameters of the methods: no longer set in the admin GUI (ADR 113). The
# core is fixed (ADR 090) and calibrated for Gate β point 2, so the false-alarm rate holds
# and results of installations can be compared. Values stored before stay in the
# history but are ignored (``parse_stored``); the environment still sets them.
REMOVED_KEYS: frozenset[str] = frozenset(
    {
        "correlation_max_q",
        "correlation_min_r",
        "correlation_min_coverage",
        "correlation_max_lag_hours",
        "correlation_method",
        "anomaly_max_q",
        "anomaly_z_cap",
        "anomaly_baseline_days",
        "anomaly_recent_days",
        "anomaly_z",
        "anomaly_method",
        "changepoint_window_days",
        "changepoint_recent_days",
        "changepoint_min_shift",
    }
)
BY_KEY: dict[str, Spec] = {s.key: s for s in SPECS}

# Retention periods (ADR 034, ADR 094): stored by the admin GUI's page Retention in the
# same history as the analysis settings, applied by the next retention run. Their
# default comes from the edition (hacore.edition) or the installation's configuration
# (environment, the add-on's options); ``default`` here is the full edition's.
RETENTION = "Retention"
RETENTION_SPECS: tuple[Spec, ...] = (
    Spec("states_retention_days", "int", 365, RETENTION, "States", lo=1, hi=3650),
    Spec(
        "statistics_5min_retention_days",
        "int",
        365,
        RETENTION,
        "5-minute statistics",
        lo=1,
        hi=3650,
    ),
    Spec(
        "statistics_hour_retention_days",
        "int",
        5 * 365,
        RETENTION,
        "Hourly statistics",
        lo=1,
        hi=3650,
    ),
)
RETENTION_BY_KEY: dict[str, Spec] = {s.key: s for s in RETENTION_SPECS}
# Every key the admin GUI may store.
STORED_BY_KEY: dict[str, Spec] = BY_KEY | RETENTION_BY_KEY


def parse_stored(rows: list[tuple[str, Any]]) -> tuple[dict[str, Value], list[str]]:
    """Stored overrides (key, decoded JSON value) that are known and valid, and the
    problems with the others (an older or newer version may have stored them)."""
    out: dict[str, Value] = {}
    problems: list[str] = []
    for key, raw in rows:
        spec = STORED_BY_KEY.get(key)
        if spec is None:
            why = (
                "no longer set in the admin GUI (ADR 113)"
                if key in REMOVED_KEYS
                else "unknown setting"
            )
            problems.append(f"{key}: {why}, ignored")
            continue
        try:
            out[key] = spec.parse(raw)
        except ValueError as err:
            problems.append(f"{err}, ignored")
    return out, problems
