"""Shared by every test suite of the repository."""

import pytest

from hacore import data_account


@pytest.fixture(autouse=True)
def _data_account_warning_not_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    """The data-account warning is logged at most once an hour per process (ADR 126 D);
    each test starts as a fresh process would."""
    monkeypatch.setattr(data_account, "_last_warning", None)
