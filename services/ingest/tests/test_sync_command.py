"""``xomtra-ingest sync``: with ``--start`` it reads the statistics again from there."""

from datetime import UTC, datetime
from typing import Any

import pytest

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
