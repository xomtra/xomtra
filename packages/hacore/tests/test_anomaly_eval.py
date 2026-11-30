"""The synthetic evaluation of the anomalies (Gate β point 2)."""

from collections import Counter

import pytest

from hacore.synthetic import anomaly_eval as ev


def _null(anomalies: int, weather: int = 0, start: str = "2025-01-06") -> ev.Result:
    return ev.Result(
        "apartment",
        0,
        start,
        series=100,
        weeks_scanned=100.0,
        weeks_grid=1300.0,
        anomalies=anomalies,
        anomalies_weather=weather,
    )


def test_rates_are_per_scanned_series_week() -> None:
    planted = ev.Result("apartment", 0, "2025-01-06")
    planted.planted = Counter({"spike": 4, "level_shift": 2})
    planted.found = Counter({"spike": 3})
    out = ev.summarise([_null(2, 1), _null(0, start="2025-07-07")], [planted])
    assert out["per_100_series_weeks"] == 1.0  # 2 in 200 scanned series-weeks
    assert out["per_100_series_weeks_without_weather"] == 0.5
    assert out["per_100_series_weeks_of_grid"] == round(200 / 2600, 4)
    assert out["per_100_by_start"]["2025-01-06"]["per_100_series_weeks"] == 2.0
    assert out["recall"] == {"level_shift": 0.0, "spike": 0.75}


def test_a_small_run_end_to_end() -> None:
    null, planted = ev.run(seeds=1, series=20, starts=ev.STARTS[:1], archetypes=("apartment",))
    assert len(null) == len(planted) == 1
    r = null[0]
    assert r.series > 0
    assert r.weeks_scanned == r.series  # recent_days = 7
    assert r.weeks_grid > 12 * r.series  # the whole window, about 13 weeks
    assert set(planted[0].found) <= set(planted[0].planted)


def test_check_fails_above_the_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev, "run", lambda **_k: ([_null(5)], []))
    assert ev.main(["--check"]) == 1
    assert ev.main([]) == 0  # without --check only reported
    monkeypatch.setattr(ev, "run", lambda **_k: ([_null(1)], []))
    assert ev.main(["--check"]) == 0
