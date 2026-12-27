"""Spoken briefing for voice assistants (ADR 126 point H, tool ``get_brief``).

At most five short sentences, no tables and no identifiers: entities are named by their
name and area from the catalog, never by entity_id. The rows come from the caller's
filtered views (``DataAccess.get_brief``), so a hidden entity is never in them.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Any

type Row = dict[str, Any]

MAX_SENTENCES = 5
MAX_FINDINGS = 3  # sentences 2-4; 1 is the summary, 5 a note
NAME_CHARS = 60
STALE_AFTER = timedelta(hours=36)
PERIOD_LABEL = {"day": "the last day", "week": "the last week"}
ORDER = {"anomaly": 0, "change_point": 1, "correlation": 2}
NOUNS = {
    "anomaly": ("unusual reading", "unusual readings"),
    "change_point": ("lasting change", "lasting changes"),
    "correlation": ("new pattern", "new patterns"),
}
# Values are spoken only for measurements; a share or count per hour reads badly.
VALUE_METRICS = frozenset({"mean"})
_SPACES = re.compile(r"\s+")


def compose(
    findings: list[Row] | None,
    counts: dict[str, int],
    *,
    period: str,
    last_run: datetime | None,
    now: datetime,
    kept: bool = False,
    states_age: timedelta | None = None,
    states_beyond: bool = False,
    states_unknown: bool = False,
) -> list[str]:
    """Sentences of the briefing. ``findings`` is None when the role may not read the
    findings or the analysis has not written any yet. ``kept``: the last analysis found
    nothing without a reason, so earlier findings are shown (ADR 165)."""
    label = PERIOD_LABEL[period]
    counts = {t: n for t, n in counts.items() if t in NOUNS and n > 0}
    if findings is None:
        sentences = ["There are no analysis results to report yet."]
    elif not counts:
        sentences = [f"Nothing new or unusual in {label}."]
    else:
        kinds = sorted(counts, key=ORDER.__getitem__)
        parts = [_count(counts[t], *NOUNS[t]) for t in kinds]
        sentences = [f"In {label} the analysis found {_join(parts)}."]
        ranked = sorted(findings, key=lambda r: ORDER.get(str(r.get("finding_type")), 9))
        sentences += [
            f"From an earlier analysis: {s}" if r.get("stale") else s
            for r in ranked[:MAX_FINDINGS]
            if (s := _finding(r))
        ]
    # Warnings always fit (ADR 135 point 6): the voice assistant reads speech out whole.
    warnings: list[str] = []
    if last_run is not None and now - last_run > STALE_AFTER:
        days = max(1, round((now - last_run) / timedelta(days=1)))
        warnings.append(
            f"The last analysis ran {_count(days, 'day', 'days')} ago, so this may be out of date."
        )
    if kept:
        warnings.append(
            "Part of the last analysis unexpectedly found nothing, so something may be missing."
        )
    if states_age is not None:
        hours = max(1, round(states_age / timedelta(hours=1)))
        span = (
            _count(hours, "hour", "hours")
            if hours <= 48
            else _count(round(states_age / timedelta(days=1)), "day", "days")
        )
        more = "more than " if states_beyond else ""
        warnings.append(f"Home data may be out of date: nothing new was stored for {more}{span}.")
    if states_unknown:
        warnings.append("It could not be checked how current the home data are.")
    if not warnings and findings and sum(counts.values()) > len(sentences) - 1:
        sentences.append("Ask for details to hear the rest.")
    return sentences[: MAX_SENTENCES - len(warnings)] + warnings


def _finding(row: Row) -> str | None:
    who = _who(row.get("entity_name"), row.get("entity_area"))
    kind = row.get("finding_type")
    score = _number(row.get("score")) or 0.0
    if kind == "anomaly":
        return f"{who} was {'higher' if score >= 0 else 'lower'} than usual{_values(row)}."
    if kind == "change_point":
        return f"{who} changed lastingly {'up' if score >= 0 else 'down'}{_values(row, 'shift')}."
    if kind == "correlation":
        other = _who(row.get("related_name"), row.get("related_area"), fallback="another sensor")
        return f"{who} and {other} tend to move together."
    return None


def _who(name: Any, area: Any, fallback: str = "One sensor") -> str:
    text = _clean(name)
    if not text:
        return fallback
    room = _clean(area)
    if room and room.casefold() not in text.casefold():
        text = f"{text} in {room}"
    return text


def _values(row: Row, style: str = "usual") -> str:
    if row.get("metric") not in VALUE_METRICS:
        return ""
    observed, expected = _number(row.get("observed")), _number(row.get("expected"))
    if observed is None or expected is None:
        return ""
    unit = _clean(row.get("unit"))
    unit = f" {unit}" if unit else ""
    if style == "shift":
        return f", from about {_fmt(expected)} to {_fmt(observed)}{unit}"
    return f", about {_fmt(observed)}{unit} instead of {_fmt(expected)}{unit}"


def _clean(value: Any) -> str:
    """One line of plain text, short enough to speak."""
    if not isinstance(value, str):
        return ""
    text = _SPACES.sub(" ", value).strip()
    return text if len(text) <= NAME_CHARS else text[: NAME_CHARS - 1].rstrip() + "…"


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _fmt(value: float) -> str:
    text = f"{value:.0f}" if abs(value) >= 100 else f"{value:.1f}"
    text = text.removesuffix(".0")
    return "0" if text in {"-0", "-0.0"} else text


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
