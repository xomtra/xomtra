from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import duckdb
import numpy as np
import pytest

from hacore import anomalies as an
from hacore.exclusions import ExclusionLabels

NOW = datetime(2026, 6, 1, 12, 30, tzinfo=UTC)
END = NOW.replace(minute=0)
DAYS = 70
HOURS = DAYS * 24


@pytest.fixture
def plain() -> Iterator[duckdb.DuckDBPyConnection]:
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    con.execute("ATTACH ':memory:' AS lake")
    try:
        yield con
    finally:
        con.close()


def insert_stats(con: duckdb.DuckDBPyConnection, series: dict[str, np.ndarray]) -> None:
    hours = [END - timedelta(hours=HOURS - i) for i in range(HOURS)]
    rows = [
        (sid, "hour", h, float(v))
        for sid, values in series.items()
        for h, v in zip(hours, values, strict=True)
        if not np.isnan(v)
    ]
    cols = list(zip(*rows, strict=True))
    con.execute(
        "INSERT INTO lake.silver.statistics BY NAME SELECT unnest($1) AS statistic_id, "
        "unnest($2) AS period, unnest($3) AS period_start, unnest($4) AS mean",
        [list(c) for c in cols],
    )


def seed(con: duckdb.DuckDBPyConnection) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(1)
    t = np.arange(HOURS)
    daily = np.sin(2 * np.pi * t / 24)
    weekend = ((t // 24) % 7 >= 5).astype(float)
    power = 100 + 40 * daily + 30 * weekend + rng.normal(0, 5, HOURS)
    power[-30:-25] += 120  # five unusual hours a day ago
    power[-60] -= 80  # one unusual hour
    level = 20 + rng.normal(0, 0.5, HOURS) + 0.3 * daily
    level[-12 * 24 :] += 4  # a lasting shift 12 days ago
    normal = 50 + 10 * daily + rng.normal(0, 2, HOURS)
    outside = 10 + 5 * daily + rng.normal(0, 0.5, HOURS)
    series = {
        "sensor.power": power,
        "sensor.level": level,
        "sensor.normal": normal,
        "sensor.outside": outside,
    }
    con.execute("CREATE SCHEMA lake.silver")
    con.execute(
        "CREATE TABLE lake.silver.statistics (statistic_id VARCHAR, period VARCHAR, "
        "period_start TIMESTAMPTZ, mean DOUBLE, min DOUBLE, max DOUBLE, state DOUBLE, "
        "sum DOUBLE, last_reset TIMESTAMPTZ, source VARCHAR)"
    )
    insert_stats(con, series)
    con.execute(
        "CREATE TABLE lake.silver.entities "
        "(entity_id VARCHAR, device_id VARCHAR, label_ids VARCHAR[])"
    )
    return series


def params(**kw: object) -> an.AnomalyParams:
    base: dict[str, object] = {"timezone": "Europe/Prague", "outside_temp": "sensor.outside"}
    base.update(kw)
    return an.AnomalyParams(**base)  # type: ignore[arg-type]


def rows(con: duckdb.DuckDBPyConnection, kind: str) -> list[dict[str, object]]:
    cur = con.execute(
        "SELECT * FROM lake.catalog.finding WHERE finding_type = ? ORDER BY rank", [kind]
    )
    cols = [d[0] for d in cur.description or []]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def test_anomaly_episode_found_v1(plain: duckdb.DuckDBPyConnection) -> None:
    seed(plain)
    res = an.run(plain, params(method="v1"), now=NOW)
    assert res.notes == []
    found = rows(plain, "anomaly")
    power = [f for f in found if f["entity_id"] == "sensor.power"]
    long = next(f for f in power if not f["flags"])
    assert long["period_start"] == END - timedelta(hours=30)
    assert long["period_end"] == END - timedelta(hours=25)
    assert long["n_eff"] == 5
    assert float(long["score"]) > 10  # type: ignore[arg-type]
    assert float(long["observed"]) - float(long["expected"]) > 80  # type: ignore[arg-type]
    assert long["window_days"] == 7
    assert long["rank"] == 1
    short = next(f for f in power if f["flags"])
    assert "short" in short["flags"]  # type: ignore[operator]
    assert float(short["score"]) < 0  # type: ignore[arg-type]
    # the outside temperature is a driver, not a candidate; noise stays quiet
    assert not [f for f in found if f["entity_id"] == "sensor.outside"]
    assert not [f for f in found if f["entity_id"] == "sensor.normal" and not f["flags"]]
    flagged = [bool(f["flags"]) for f in found]
    assert flagged == sorted(flagged)


def test_anomaly_episode_found_v2(plain: duckdb.DuckDBPyConnection) -> None:
    """v2: the five unusual hours get a conformal p-value and q; the noise stays quiet.
    With three series the reference is small (168 series-days), so the single unusual
    hour does not pass BH: that is the price of the calibration in a tiny installation."""
    seed(plain)
    res = an.run(plain, params(), now=NOW)
    sig = res.significance["anomaly"]
    assert sig["reference_size"] > 0
    found = rows(plain, "anomaly")
    long = next(f for f in found if f["entity_id"] == "sensor.power" and not f["flags"])
    assert long["period_start"] == END - timedelta(hours=30)
    assert long["n_eff"] == 5
    assert float(long["q_value"]) <= 0.05  # type: ignore[arg-type]
    assert float(long["p_value"]) <= float(long["q_value"])  # type: ignore[arg-type]
    assert not [f for f in found if f["entity_id"] == "sensor.normal"]
    # The level shift 12 days ago makes the recent week unusual: flagged, not new.
    shifted = [f for f in found if f["entity_id"] == "sensor.level"]
    assert all("level_shift" in f["flags"] for f in shifted)  # type: ignore[operator]


def test_change_point_found_v1(plain: duckdb.DuckDBPyConnection) -> None:
    seed(plain)
    an.run(plain, params(method="v1"), now=NOW)
    found = rows(plain, "change_point")
    assert [f["entity_id"] for f in found] == ["sensor.level"]
    assert float(found[0]["score"]) > 3  # type: ignore[arg-type]


def test_change_point_found(plain: duckdb.DuckDBPyConnection) -> None:
    seed(plain)
    an.run(plain, params(), now=NOW)
    found = rows(plain, "change_point")
    assert [f["entity_id"] for f in found] == ["sensor.level"]
    cp = found[0]
    start = cp["period_start"]
    assert isinstance(start, datetime)
    assert abs((start - (END - timedelta(days=12))).total_seconds()) <= 24 * 3600
    assert float(cp["observed"]) - float(cp["expected"]) == pytest.approx(4, abs=0.5)  # type: ignore[arg-type]
    assert float(cp["score"]) > 3  # type: ignore[arg-type]
    assert float(cp["q_value"]) <= 0.05  # type: ignore[arg-type]
    assert cp["window_days"] == 90


def test_rerun_replaces_and_keeps_first_detected(plain: duckdb.DuckDBPyConnection) -> None:
    seed(plain)
    an.run(plain, params(), now=NOW)
    first = {f["finding_id"]: f for f in rows(plain, "anomaly")}
    later = NOW + timedelta(minutes=10)
    an.run(plain, params(), now=later)
    second = rows(plain, "anomaly")
    assert {f["finding_id"] for f in second} == set(first)
    assert all(f["first_detected_at"] == NOW and f["detected_at"] == later for f in second)


def test_labelled_entities_left_out(plain: duckdb.DuckDBPyConnection) -> None:
    seed(plain)
    plain.execute(
        "INSERT INTO lake.silver.entities VALUES "
        "('sensor.power', NULL, ['xomtra_no_analysis']), ('sensor.level', NULL, [])"
    )
    res = an.run(plain, params(), now=NOW)
    assert res.series_excluded == 1
    assert not [f for f in rows(plain, "anomaly") if f["entity_id"] == "sensor.power"]


def test_custom_label(plain: duckdb.DuckDBPyConnection) -> None:
    seed(plain)
    plain.execute(
        "INSERT INTO lake.silver.entities VALUES ('sensor.power', NULL, ['private']), "
        "('sensor.level', NULL, ['xomtra_no_analysis'])"
    )
    labels = ExclusionLabels(no_analysis="private")
    res = an.run(plain, params(labels=labels), now=NOW)
    assert res.series_excluded == 1
    found = {f["entity_id"] for f in rows(plain, "anomaly") + rows(plain, "change_point")}
    assert "sensor.power" not in found
    assert "sensor.level" in found


def test_weather_flag(plain: duckdb.DuckDBPyConnection) -> None:
    series = seed(plain)
    plain.execute("DELETE FROM lake.silver.statistics WHERE statistic_id = 'sensor.outside'")
    outside = series["sensor.outside"].copy()
    outside[-30:-25] -= 25  # a cold snap in the same hours
    insert_stats(plain, {"sensor.outside": outside})
    an.run(plain, params(), now=NOW)
    long = next(
        f for f in rows(plain, "anomaly") if f["entity_id"] == "sensor.power" and f["n_eff"] == 5
    )
    assert "weather" in long["flags"]  # type: ignore[operator]


def test_weather_findings_need_a_stronger_effect(plain: duckdb.DuckDBPyConnection) -> None:
    """ADR 079: an anomaly flagged ``weather`` is reported only from
    ``weather_min_effect_z``; the run counts the ones held back."""
    series = seed(plain)
    plain.execute("DELETE FROM lake.silver.statistics WHERE statistic_id = 'sensor.outside'")
    outside = series["sensor.outside"].copy()
    outside[-30:-25] -= 25
    insert_stats(plain, {"sensor.outside": outside})
    first = an.run(plain, params(weather_min_effect_z=0.0), now=NOW)
    weather = [f for f in rows(plain, "anomaly") if "weather" in f["flags"]]  # type: ignore[operator]
    assert weather
    assert first.significance[an.ANOMALY]["weather_held"] == 0
    res = an.run(plain, params(weather_min_effect_z=float("inf")), now=NOW)
    assert res.significance[an.ANOMALY]["weather_held"] == len(weather)
    assert res.anomalies == first.anomalies - len(weather)


def test_weather_change_points_need_a_stronger_shift(
    plain: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 079: a change point flagged ``weather`` is reported only from
    ``weather_min_shift_lr``, not from the anomalies' ``weather_min_effect_z``."""
    seed(plain)
    monkeypatch.setattr(an, "_shift_at", lambda *_a: 10.0)  # the outside moved at every split
    first = an.run(plain, params(weather_min_shift_lr=0.0, weather_min_effect_z=99.0), now=NOW)
    found = rows(plain, "change_point")
    assert [f["entity_id"] for f in found] == ["sensor.level"]
    assert "weather" in found[0]["flags"]  # type: ignore[operator]
    shift = abs(float(found[0]["score"]))  # type: ignore[arg-type]
    assert first.significance[an.CHANGE_POINT]["weather_held"] == 0
    held = an.run(plain, params(weather_min_shift_lr=shift + 0.01), now=NOW)
    assert held.change_points == 0
    assert held.significance[an.CHANGE_POINT]["weather_held"] == 1


def test_held_for_weather() -> None:
    assert an._held_for_weather({"flags": ["weather"], "score": -5.9}, 6.0)
    assert not an._held_for_weather({"flags": ["weather"], "score": -6.0}, 6.0)
    assert not an._held_for_weather({"flags": ["short"], "score": 3.1}, 6.0)


def test_empty_lake(plain: duckdb.DuckDBPyConnection) -> None:
    res = an.run(plain, params(), now=NOW)
    assert res.notes == ["not enough data in the window"]
    assert rows(plain, "anomaly") == []


def test_episodes() -> None:
    z = np.array([0, 5, 6, 0, 5, 0, 0, -5, -6, 0, 5], dtype=float)
    assert an.episodes(z, 4) == [(1, 4, 6.0, 3), (7, 8, -6.0, 2), (10, 10, 5.0, 1)]


def test_best_shift() -> None:
    rng = np.random.default_rng(5)
    x = np.concatenate([rng.normal(0, 1, 60), rng.normal(5, 1, 20)])
    s = an.best_shift(x, 30)
    assert s is not None
    assert abs(s.split - 60) <= 1
    assert s.shift > 3
    assert s.consistent > 0.9
    flat = rng.normal(0, 1, 80)
    f = an.best_shift(flat, 30)
    assert f is None or abs(f.shift) < 3


def test_on_ducklake(lake: duckdb.DuckDBPyConnection) -> None:
    seed(lake)
    res = an.run(lake, params(), now=NOW)
    assert res.anomalies > 0
    assert res.change_points == 1


def test_ar1_surrogates_keep_scale_and_autocorrelation() -> None:
    rng = np.random.default_rng(9)
    e = rng.normal(0, 1, 2000)
    x = np.empty_like(e)
    x[0] = e[0]
    for i in range(1, len(e)):
        x[i] = 0.6 * x[i - 1] + e[i]
    sur = an._ar1_surrogates(x, 0.6, 20, rng)
    assert sur.shape == (20, 2000)
    assert np.std(sur) == pytest.approx(np.std(x), rel=0.1)
    lag1 = np.mean([np.corrcoef(s[:-1], s[1:])[0, 1] for s in sur])
    assert lag1 == pytest.approx(0.6, abs=0.05)


def test_change_points_v2_quiet_on_autocorrelated_noise() -> None:
    """Many autocorrelated series without a change: BH over series keeps the false
    change points rare (block permutations of weeks would have too little power to
    find real ones; AR(1) surrogates keep both)."""
    rng = np.random.default_rng(10)
    days, n = 90, 60
    hours = np.array([END - timedelta(hours=days * 24 - i) for i in range(days * 24)])
    daily = np.empty((days, n))
    daily[0] = rng.normal(0, 1, n)
    for d in range(1, days):
        daily[d] = 0.7 * daily[d - 1] + rng.normal(0, 1, n)
    values = np.repeat(daily, 24, axis=0) + rng.normal(0, 0.3, (days * 24, n))
    values[-10 * 24 :, 0] += 12  # one real change 10 days ago (~3.6 long-run SD)
    series = [an.corr.Series(f"sensor.s{j}", "mean", None) for j in range(n)]
    local = np.array([h.hour for h in hours])
    grid = an.corr.Grid(
        hours=hours,
        local_hour=local,
        local_dow=np.ones(len(hours)),
        series=series,
        values=values,
    )
    found, stats = an.detect_change_points_v2(grid, an.AnomalyParams(timezone="UTC"))
    assert stats["tested"] == n
    ids = [f["entity_id"] for f in found]
    assert "sensor.s0" in ids
    assert len(ids) <= 3


def _daily_grid(daily: an.FloatArray) -> an.corr.Grid:
    days, n = daily.shape
    end = END.replace(hour=0)  # whole days in UTC
    hours = np.array([end - timedelta(hours=days * 24 - i) for i in range(days * 24)])
    return an.corr.Grid(
        hours=hours,
        local_hour=np.array([h.hour for h in hours]),
        local_dow=np.ones(len(hours)),
        series=[an.corr.Series(f"sensor.s{j}", "mean", None) for j in range(n)],
        values=np.repeat(daily, 24, axis=0),
    )


def _ar1_days(days: int, n: int, seed: int) -> an.FloatArray:
    rng = np.random.default_rng(seed)
    out = np.zeros((days + 30, n))
    phi = rng.uniform(0, 0.8, n)
    for d in range(1, days + 30):
        out[d] = phi * out[d - 1] + rng.normal(0, 1, n)
    return out[30:]


def test_change_points_v2_survive_series_with_an_outlying_first_day() -> None:
    """ADR 165: the surrogates of a nearly constant series with an outlying first day
    contain that day, so its deviation has to as well. Without it a few such series owned
    the pooled null and no change point of any series passed."""
    daily = _ar1_days(90, 120, 5)
    daily[-10:, :5] += 25
    rng = np.random.default_rng(6)
    daily[:, -30:] = 1e-3 * rng.normal(size=(90, 30))
    daily[0, -30:] += rng.uniform(1, 20, 30)
    found, _ = an.detect_change_points_v2(_daily_grid(daily), an.AnomalyParams(timezone="UTC"))
    assert {f"sensor.s{j}" for j in range(5)} <= {f["entity_id"] for f in found}


def test_change_points_v2_surrogates_fit_a_split_of_their_own() -> None:
    """ADR 165: the null has the scale of the statistic. The fitted split lowers the
    deviation of every series, so surrogates that are not fitted give a null that is too
    small: with 45 days of history these homes without a change got 18 false change
    points."""
    false = 0
    for seed in range(8):
        grid = _daily_grid(_ar1_days(45, 300, 40 + seed))
        found, stats = an.detect_change_points_v2(grid, an.AnomalyParams(timezone="UTC"))
        assert stats["tested"] == 300
        false += len(found)
    assert false <= 6


def test_refitted_shifts_match_the_statistic_of_a_single_series() -> None:
    rng = np.random.default_rng(8)
    v = rng.normal(size=(4, 60))
    splits = np.arange(30, 54)
    stats = an._refitted_shifts(v, splits)
    for row, stat in zip(v, stats, strict=True):
        shift = [abs(row[k:].mean() - row[:k].mean()) * np.sqrt(k * (60 - k) / 60) for k in splits]
        k = int(splits[int(np.argmax(shift))])
        resid = np.concatenate([row[:k] - row[:k].mean(), row[k:] - row[k:].mean()])
        assert stat == pytest.approx(max(shift) / an._long_run_sd(resid, an._day_ar1(resid)))
    assert an._refitted_shifts(np.zeros((2, 60)), splits).tolist() == [0.0, 0.0]


def test_change_points_v2_need_42_known_days() -> None:
    daily = _ar1_days(60, 200, 9)
    daily[-10:, :2] += 40
    daily[:19, 0] = np.nan  # 41 known days
    daily[:18, 1] = np.nan  # 42
    found, stats = an.detect_change_points_v2(_daily_grid(daily), an.AnomalyParams(timezone="UTC"))
    ids = {f["entity_id"] for f in found}
    assert "sensor.s0" not in ids
    assert "sensor.s1" in ids
    assert (stats["tested"], stats["short_history"]) == (199, 1)


def test_anomalies_v2_nearly_constant_series_do_not_own_the_reference() -> None:
    """A sensor stuck at one value with rare jumps has a robust scale near 0 and z in
    the millions. Without the resolution floor and the z cap a few of them made the
    pooled reference so heavy that nothing passed (homelab, 0.4.0)."""
    rng = np.random.default_rng(3)
    days, n, stuck = 63, 40, 5
    t = days * 24
    hours = np.array([END - timedelta(hours=t - i) for i in range(t)])
    values = rng.normal(0, 1, (t, n))
    for j in range(n - stuck, n):
        values[:, j] = 20.0 + rng.normal(0, 1e-6, t)  # stuck, float jitter only
        jumps = rng.choice(t - 7 * 24, 3, replace=False)
        values[jumps, j] += rng.uniform(5, 50, 3)  # rare one-hour jumps in the baseline
    values[-36:-24, 0] += 15  # one real 12-hour episode in the recent week
    series = [an.corr.Series(f"sensor.s{j}", "mean", None) for j in range(n)]
    local = np.array([h.hour for h in hours])
    dow = np.array([h.isoweekday() for h in hours])
    grid = an.corr.Grid(hours=hours, local_hour=local, local_dow=dow, series=series, values=values)
    found, stats = an.detect_anomalies_v2(grid, an.AnomalyParams(timezone="UTC"))
    assert stats["candidates"] > 0
    assert "sensor.s0" in [f["entity_id"] for f in found]
    assert an._episode_stat(1e6, 4) == pytest.approx(an.Z_CAP * 2)


def test_anomalies_v2_heavy_tailed_series_are_scaled_by_their_use() -> None:
    """Appliances idle most hours: the robust scale is the idle noise and every use is a
    z in the hundreds, capped. Without the tail floor such series fill the reference at
    the cap and a long episode cannot stand out (IDEAL, 0.4.1)."""
    rng = np.random.default_rng(4)
    days, n = 63, 30
    t = days * 24
    hours = np.array([END - timedelta(hours=t - i) for i in range(t)])
    use = rng.random((t, n)) < 0.1
    values = 5 + rng.normal(0, 0.5, (t, n)) + use * rng.lognormal(5, 1, (t, n))
    values[-40:-30, 0] = 1000.0  # a 1 kW load left on for 10 hours in the recent week
    series = [an.corr.Series(f"sensor.a{j}", "mean", None) for j in range(n)]
    local = np.array([h.hour for h in hours])
    dow = np.array([h.isoweekday() for h in hours])
    grid = an.corr.Grid(hours=hours, local_hour=local, local_dow=dow, series=series, values=values)
    found, _ = an.detect_anomalies_v2(grid, an.AnomalyParams(timezone="UTC"))
    assert [f["entity_id"] for f in found] == ["sensor.a0"]
    floor = an._tail_floor(values, np.ones(t, dtype=bool), an.Expectation(np.zeros((t, n)), None))
    assert floor[1] > 10 * 0.5  # far above the idle noise


def test_resolution() -> None:
    v = np.array([[1.0, 0.0], [1.5, 0.0], [2.0, 0.0], [np.nan, 0.0]])
    res = an._resolution(v, np.ones(4, dtype=bool))
    assert res[0] == pytest.approx(0.5)
    assert res[1] == 0.0


@pytest.mark.parametrize("method", ["v1", "v2"])
def test_run_reports_what_the_shared_detection_finds(
    plain: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """``run`` stores exactly what :func:`hacore.anomalies.detect` returns, which the
    synthetic evaluation (``hacore.synthetic.anomaly_eval``) measures."""
    seed(plain)
    calls: list[tuple[object, ...]] = []
    real = an.detect

    def spy(grid: object, p: an.AnomalyParams) -> tuple[object, ...]:
        out = real(grid, p)  # type: ignore[arg-type]
        calls.append(out)
        return out

    monkeypatch.setattr(an, "detect", spy)
    res = an.run(plain, params(method=method), now=NOW)
    assert len(calls) == 1
    _, change_points, anomalies, significance = calls[0]
    assert {f["finding_id"] for f in rows(plain, "anomaly")} == {
        f["finding_id"]
        for f in anomalies  # type: ignore[attr-defined]
    }
    assert {f["finding_id"] for f in rows(plain, "change_point")} == {
        f["finding_id"]
        for f in change_points  # type: ignore[attr-defined]
    }
    assert anomalies  # the seeded episode
    assert change_points  # the level shift
    assert res.series_used == 3  # the cleaned grid, without the outside temperature
    # ADR 108 point 6: the stored results say in which zone the hours were counted
    assert {
        r[0]
        for r in plain.execute("SELECT DISTINCT time_zone FROM lake.catalog.finding").fetchall()
    } == {params().timezone}
    if method == "v1":
        assert significance is None
    else:
        assert res.significance == significance
        # The count of the test itself, before the merge into change points (ADR 118).
        merged = res.significance["anomaly"]["merged_into_change_point"]
        history = plain.execute(
            "SELECT finding_type, window_days, accepted FROM lake.catalog.analysis_history "
            "ORDER BY 1"
        ).fetchall()
        assert history == [
            ("anomaly", params().recent_days, len(anomalies) + merged),  # type: ignore[arg-type]
            ("change_point", params().changepoint_days, len(change_points)),  # type: ignore[arg-type]
        ]


def test_zeros_enter_the_history(plain: duckdb.DuckDBPyConnection) -> None:
    """ADR 165 part C: enough data and nothing found is a zero, too little data is not."""
    seed(plain)
    stored = "SELECT finding_type, accepted FROM lake.catalog.analysis_history ORDER BY 1"
    an.run(plain, params(method="v2", min_effect_z=1e6, min_shift_lr=1e6), now=NOW)
    assert rows(plain, "anomaly") == rows(plain, "change_point") == []
    assert plain.execute(stored).fetchall() == [("anomaly", 0), ("change_point", 0)]
    plain.execute("DELETE FROM lake.catalog.analysis_history")
    an.run(plain, params(method="v2"), now=NOW + timedelta(days=365))
    assert plain.execute(stored).fetchall() == []


def test_kept_level_shifts_do_not_enter_the_anomalies(plain: duckdb.DuckDBPyConnection) -> None:
    """ADR 165 points 9 and 13: the shifts stay after a zero, the anomalies are those of a
    run without any stored shift."""
    seed(plain)
    an.run(plain, params(method="v2"), now=NOW)
    shifts = rows(plain, "change_point")
    assert shifts
    zero = params(method="v2", min_shift_lr=1e6)
    plain.execute("DELETE FROM lake.catalog.finding")
    an.run(plain, zero, now=NOW + timedelta(minutes=1))
    without = rows(plain, "anomaly")
    assert without
    assert rows(plain, "change_point") == []

    an.run(plain, params(method="v2"), now=NOW + timedelta(minutes=2))
    plain.execute("DELETE FROM lake.catalog.analysis_history")
    plain.execute("DELETE FROM lake.catalog.analysis_guard")
    for days in (3, 2, 1):
        an.run_history.record(
            plain,
            [an.run_history.Layer(20)],
            finding_type="change_point",
            window_days=zero.changepoint_days,
            thresholds=an._thresholds(zero)["change_point"],
            now=NOW - timedelta(days=days),
            alias="lake",
        )
    an.run(plain, zero, now=NOW + timedelta(minutes=3))
    kept = rows(plain, "change_point")
    assert [r["finding_id"] for r in kept] == [r["finding_id"] for r in shifts]
    assert all(r["stale"] for r in kept)
    result = rows(plain, "anomaly")
    changing = ("detected_at", "first_detected_at", "last_confirmed_at")
    assert [{k: v for k, v in r.items() if k not in changing} for r in result] == [
        {k: v for k, v in r.items() if k not in changing} for r in without
    ]
    assert not any(r["stale"] for r in result)


def _trend_grid() -> an.corr.Grid:
    """40 noisy series; five of them start to rise four weeks before the end (spring:
    the trend begins inside the baseline), one has a real 12-hour episode in the recent
    week."""
    rng = np.random.default_rng(5)
    days, n, rising = 63, 40, 5
    t = days * 24
    hours = np.array([END - timedelta(hours=t - i) for i in range(t)])
    values = rng.normal(0, 1, (t, n))
    for j in range(n - rising, n):
        values[-28 * 24 :, j] += np.arange(28 * 24) * 1.2 / (7 * 24)
    values[-36:-24, 0] += 15
    series = [an.corr.Series(f"sensor.s{j}", "mean", None) for j in range(n)]
    local = np.array([h.hour for h in hours])
    dow = np.array([h.isoweekday() for h in hours])
    return an.corr.Grid(hours=hours, local_hour=local, local_dow=dow, series=series, values=values)


def test_anomalies_v2_level_follows_a_trend() -> None:
    """ADR 117: a trend that began inside the baseline puts the recent week above the
    median of the whole baseline, so without the level every rising series is an
    anomaly; with the level of the last 14 days they stay quiet and the real episode is
    still found."""
    grid = _trend_grid()
    rising = {f"sensor.s{j}" for j in range(35, 40)}
    old, _ = an.detect_anomalies_v2(grid, an.AnomalyParams(timezone="UTC", level_days=0))
    assert rising <= {f["entity_id"] for f in old}
    new, _ = an.detect_anomalies_v2(grid, an.AnomalyParams(timezone="UTC"))
    ids = {f["entity_id"] for f in new}
    assert "sensor.s0" in ids
    assert not ids & rising


def test_level_of_the_scored_hours() -> None:
    """The shift comes from the last baseline hours before a block, or after it for the
    oldest block; the baseline itself is not moved."""
    resid = np.zeros((10 * 24, 1))
    resid[:, 0] = np.repeat(np.arange(10.0), 24)  # residual = day number
    baseline = np.ones(10 * 24, dtype=bool)
    baseline[9 * 24 :] = False  # the recent day
    baseline[:24] = False  # before the baseline window
    baseline[3 * 24 : 4 * 24] = False  # a held-out day inside
    shift = an._level(resid, baseline, 2 * 24)
    assert shift[9 * 24, 0] == pytest.approx(7.5)  # days 7 and 8
    assert shift[3 * 24, 0] == pytest.approx(1.5)  # days 1 and 2
    longer = an._level(resid, baseline, 4 * 24)
    assert longer[3 * 24, 0] == pytest.approx(5.5)  # only 2 days before: days 4-7 after
    assert not shift[baseline].any()
    # the oldest held-out day, joined to the hours before the window: baseline days 2
    # and 4 after it (day 3 is held out as well)
    oldest = baseline.copy()
    oldest[24 : 2 * 24] = False
    first = an._level(resid, oldest, 2 * 24)
    assert first[24, 0] == pytest.approx(3.0)
    assert first[0, 0] == pytest.approx(3.0)  # never scored


def test_anomalies_v2_level_keeps_the_reference_on_stationary_series() -> None:
    """Without a trend the level is about zero: the reference (each baseline week
    against the others, the oldest one leveled by the days after it) and the findings
    stay those of the whole-baseline median."""
    rng = np.random.default_rng(7)
    days, n = 63, 40
    t = days * 24
    hours = np.array([END - timedelta(hours=t - i) for i in range(t)])
    values = rng.normal(0, 1, (t, n))
    values[-36:-24, 0] += 15
    series = [an.corr.Series(f"sensor.s{j}", "mean", None) for j in range(n)]
    local = np.array([h.hour for h in hours])
    dow = np.array([h.isoweekday() for h in hours])
    grid = an.corr.Grid(hours=hours, local_hour=local, local_dow=dow, series=series, values=values)
    old, old_stats = an.detect_anomalies_v2(grid, an.AnomalyParams(timezone="UTC", level_days=0))
    new, new_stats = an.detect_anomalies_v2(grid, an.AnomalyParams(timezone="UTC"))
    assert {f["entity_id"] for f in new} == {f["entity_id"] for f in old} == {"sensor.s0"}
    assert new_stats["reference_size"] == old_stats["reference_size"]
    for q in ("p50", "p90", "p99"):
        assert new_stats["reference_quantiles"][q] == pytest.approx(
            old_stats["reference_quantiles"][q], abs=0.3
        )


def test_a_lasting_shift_older_than_the_level_is_a_change_point() -> None:
    """ADR 117 trade-off: a shift that began more than 14 days before the scored week is
    part of the level, so the anomalies no longer report it; the change points (last 30
    days) do."""
    rng = np.random.default_rng(11)
    days, n = 91, 40
    t = days * 24
    hours = np.array([END - timedelta(hours=t - i) for i in range(t)])
    values = rng.normal(0, 1, (t, n))
    values[-21 * 24 :, 1] += 6  # a heater or a PV fault three weeks ago
    series = [an.corr.Series(f"sensor.s{j}", "mean", None) for j in range(n)]
    local = np.array([h.hour for h in hours])
    dow = np.array([h.isoweekday() for h in hours])
    grid = an.corr.Grid(hours=hours, local_hour=local, local_dow=dow, series=series, values=values)
    params = an.AnomalyParams(timezone="UTC")
    found, _ = an.detect_anomalies_v2(grid, params)
    assert "sensor.s1" not in {f["entity_id"] for f in found}
    cps, _ = an.detect_change_points_v2(grid, params)
    assert "sensor.s1" in {f["entity_id"] for f in cps}


def test_the_reference_weeks_follow_the_level() -> None:
    """ADR 117: every held-out baseline week is scored with the level of the days next to
    it, as the recent week is. A level step inside the baseline makes the weeks after it
    look unusual against the median of all weeks; with the level they do not, so the
    reference sample is quieter (more days without an episode, a lower 90th percentile)."""
    rng = np.random.default_rng(13)
    days, n = 63, 40
    t = days * 24
    hours = np.array([END - timedelta(hours=t - i) for i in range(t)])
    values = rng.normal(0, 1, (t, n))
    values[-21 * 24 :, :] += 3  # every series steps up two weeks before the recent week
    series = [an.corr.Series(f"sensor.s{j}", "mean", None) for j in range(n)]
    local = np.array([h.hour for h in hours])
    dow = np.array([h.isoweekday() for h in hours])
    grid = an.corr.Grid(hours=hours, local_hour=local, local_dow=dow, series=series, values=values)
    _, flat = an.detect_anomalies_v2(grid, an.AnomalyParams(timezone="UTC", level_days=0))
    _, level = an.detect_anomalies_v2(grid, an.AnomalyParams(timezone="UTC"))
    assert level["reference_quantiles"]["p90"] < flat["reference_quantiles"]["p90"] - 1
    assert level["reference_quantiles"]["zero_share"] > flat["reference_quantiles"]["zero_share"]


def test_anomalies_after_a_change_point_merge_into_it() -> None:
    """ADR 118: an anomaly after a reported change point of its series, in the direction
    of the shift, is that change point again; one in the other direction, one before it
    or on another series is another event."""
    at = END - timedelta(days=10)
    cp = {
        "entity_id": "sensor.a",
        "metric": "mean",
        "state": None,
        "period_start": at,
        "score": 4.0,
    }

    def anomaly(entity: str, days_ago: float, score: float) -> dict[str, object]:
        start = END - timedelta(days=days_ago)
        return {
            "entity_id": entity,
            "metric": "mean",
            "state": None,
            "period_start": start,
            "score": score,
        }

    same = anomaly("sensor.a", 3, 5.0)
    opposite = anomaly("sensor.a", 3, -6.0)
    before = anomaly("sensor.a", 12, 5.0)
    other = anomaly("sensor.b", 3, 5.0)
    params = an.AnomalyParams()
    kept, merged = an.merge_into_change_points([same, opposite, before, other], [cp], params)
    assert kept == [opposite, before, other]
    assert merged == 1
    # no time bound of its own: change points are reported only in the last
    # changepoint_recent_days, so an anomaly of the scanned week merges into one of those
    late_cp = {**cp, "period_start": END - timedelta(days=params.changepoint_recent_days - 1)}
    assert an.merge_into_change_points([same], [late_cp], params) == ([], 1)
    old = an.AnomalyParams(anomalies_after_change_point=True)
    assert an.merge_into_change_points([same], [cp], old) == ([same], 0)
    assert an.merge_into_change_points([same], [], params) == ([same], 0)


def _grid_with_a_step(step: float, dip: float = 0.0) -> an.corr.Grid:
    """30 noise series over 91 days; series 0 rises by ``step`` deviations 10 days before
    the end and, optionally, falls by ``dip`` for 6 hours a day before the end."""
    rng = np.random.default_rng(5)
    t, n = 91 * 24, 30
    hours = np.array([END - timedelta(hours=t - i) for i in range(t)])
    values = rng.normal(0, 1, (t, n))
    values[-10 * 24 :, 0] += step
    values[-30:-24, 0] -= dip
    series = [an.corr.Series(f"sensor.s{j}", "mean", None) for j in range(n)]
    local = np.array([h.hour for h in hours])
    dow = np.array([h.isoweekday() for h in hours])
    return an.corr.Grid(hours=hours, local_hour=local, local_dow=dow, series=series, values=values)


def test_detect_merges_the_anomalies_after_a_change_point() -> None:
    """ADR 118 in the pipeline the nightly run and the evaluation call: the step is one
    change point, its hours are no anomalies; the flag restores the former output."""
    grid = _grid_with_a_step(4.0)
    _, cps, found, stats = an.detect(grid, an.AnomalyParams(timezone="UTC"))
    assert [c["entity_id"] for c in cps] == ["sensor.s0"]
    assert found == []
    assert stats is not None
    assert stats[an.ANOMALY]["merged_into_change_point"] == 3
    before = an.AnomalyParams(timezone="UTC", anomalies_after_change_point=True)
    _, _, old, old_stats = an.detect(grid, before)
    assert [f["entity_id"] for f in old] == ["sensor.s0"] * 3
    assert old_stats is not None
    assert old_stats[an.ANOMALY]["merged_into_change_point"] == 0


def test_detect_keeps_an_anomaly_against_the_change_point() -> None:
    grid = _grid_with_a_step(4.0, dip=14.0)
    _, cps, found, _ = an.detect(grid, an.AnomalyParams(timezone="UTC"))
    assert [c["entity_id"] for c in cps] == ["sensor.s0"]
    assert [(f["entity_id"], float(f["score"]) < 0) for f in found] == [("sensor.s0", True)]
