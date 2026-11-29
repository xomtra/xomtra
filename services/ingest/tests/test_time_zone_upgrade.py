"""The one-time upgrade decision of the ingest (ADR 108)."""

import logging

import pytest

from hacore import timezone as tz
from hacore.edition import Edition
from xomtra_ingest.settings import IngestSettings, _upgrade


class Store:
    def __init__(self, *, pinned: bool = True, fail: bool = False) -> None:
        self.asked: list[bool] = []
        self.pinned, self.fail = pinned, fail

    def upgrade(self, *, keep_utc: bool, by: str) -> bool:
        if self.fail:
            raise tz.StoreError("down")
        self.asked.append(keep_utc)
        return self.pinned and keep_utc


@pytest.mark.parametrize(
    ("edition", "env", "keep_utc"),
    [
        (Edition.FULL, "", True),  # compose without XOMTRA_TIMEZONE ran on UTC
        (Edition.FULL, " ", True),
        (Edition.FULL, "Europe/Prague", False),  # it keeps its XOMTRA_TIMEZONE anyway
        (Edition.LITE, "", False),  # the add-on ran on Home Assistant's TZ
    ],
)
def test_only_compose_without_xomtra_timezone_keeps_utc(
    edition: Edition, env: str, keep_utc: bool
) -> None:
    store = Store()
    _upgrade(store, IngestSettings(edition=edition, timezone=env))  # type: ignore[arg-type]
    assert store.asked == [keep_utc]


def test_an_unreachable_database_does_not_stop_the_ingest(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        _upgrade(Store(fail=True), IngestSettings())  # type: ignore[arg-type]
    assert "down" in caplog.text
