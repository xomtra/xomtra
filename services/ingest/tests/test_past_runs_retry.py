"""A successful retry after running out of memory is marked in the history (ADR 078)."""

from hacore import analysis_window
from xomtra_ingest import worker


def test_a_successful_retry_marks_the_window_above_as_failed() -> None:
    def night(reason: str) -> dict[str, object]:
        window = {"window_days": 90, "mode": "auto", "budget_mib": 1024, "reason": reason}
        return {"correlations": [{"window": window}], "peak_rss_mib": 500}

    retry, calm = worker.past_runs([night(analysis_window.RETRY_REASON), night("fits the budget")])
    assert retry.after_oom
    assert not calm.after_oom


def test_a_night_after_failed_nights_blocks_the_raise_back() -> None:
    """Both runs of a night ran out of memory (at 180 and 120); the next night started two
    steps shorter (90) and succeeded: 7 calm nights there do not raise it to 120."""
    window = {
        "window_days": 90,
        "mode": "auto",
        "budget_mib": 1024,
        "reason": analysis_window.STARTED_SHORTER_REASON,
    }
    started = {"correlations": [{"window": window}], "peak_rss_mib": 300}
    calm = {
        "correlations": [{"window": {**window, "reason": "fits the budget"}}],
        "peak_rss_mib": 300,
    }
    history = worker.past_runs([calm] * 7 + [started])
    assert history[-1].after_oom
    cap, why = analysis_window.guard(history, 1024)
    assert cap == 90
    assert "ran out of memory" in why
