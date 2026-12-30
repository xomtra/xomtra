"""``xomtra-ingest sync``: with ``--start`` it reads the statistics again from there."""

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from hacore import ingest
from hacore.ingest import SyncResult
from xomtra_ingest import __main__ as cli
from xomtra_ingest import tasks


@pytest.mark.parametrize("again", [False, True], ids=["new", "again"])
def test_sync(monkeypatch: pytest.MonkeyPatch, again: bool) -> None:
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(tasks, "sync_registries", lambda: calls.append(("registries",)))
    monkeypatch.setattr(tasks, "sync_statistics", lambda _s, start: calls.append(("stats", start)))
    monkeypatch.setattr(tasks, "run_transform", lambda: calls.append(("transform",)))
    monkeypatch.setattr(tasks, "restate", lambda start, end: calls.append(("restate", start)))
    since = datetime(2026, 11, 1, tzinfo=UTC)
    assert cli.main(["sync", *(["--start", since.isoformat()] if again else [])]) == 0
    expected = [("registries",), ("stats", since if again else None), ("transform",)]
    assert calls == expected + ([("restate", since)] if again else [])


@pytest.mark.parametrize("silver", [True, False], ids=["silver", "new-lake"])
@pytest.mark.parametrize("start", [None, datetime(2026, 11, 1, tzinfo=UTC)])
def test_the_start_reaches_the_reading(
    monkeypatch: pytest.MonkeyPatch, start: datetime | None, silver: bool
) -> None:
    seen: list[dict[str, Any]] = []

    async def read(_ha: Any, _con: Any, **options: Any) -> SyncResult:
        seen.append(options)
        return SyncResult(written={"hour": 3})

    monkeypatch.setattr(tasks, "_with_ha", lambda fetch, _s: asyncio.run(fetch(None, None)))
    monkeypatch.setattr(tasks, "_silver_entities_in", lambda _con: silver)
    monkeypatch.setattr(ingest, "sync_statistics", read)
    assert tasks.sync_statistics(start=start) == {"hour": 3}
    [options] = seen
    assert options["start"] == start
    assert options["note_late"] == silver  # a new lake has nothing to restate
