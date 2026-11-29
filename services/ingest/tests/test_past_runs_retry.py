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
