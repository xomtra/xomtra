"""Shared by every test suite of the repository."""

import re
from collections.abc import Collection

import pytest

from hacore import data_account


@pytest.fixture(autouse=True)
def _data_account_warning_not_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    """The data-account warning is logged at most once an hour per process (ADR 126 D);
    each test starts as a fresh process would."""
    monkeypatch.setattr(data_account, "_last_warning", None)


# Seconds of the slowest test files in CI (2026-12); every other file counts as 4. Only
# the balance of the parts depends on them: a missing or old number loses no test.
SLOW_FILES = {
    "packages/hacore/tests/test_anomaly_eval.py": 104,
    "scripts/tests/test_spike_not_released_negative.py": 75,
    "services/ingest/tests/test_transform.py": 52,
    "services/mcp-server/tests/test_admin_news_negative_restarts.py": 45,
    "packages/hacore/tests/test_negative_ducklake_reader.py": 43,
    "packages/hacore/tests/test_negative_session_confirm_db.py": 39,
    "services/ingest/tests/test_isolated.py": 31,
    "services/mcp-server/tests/test_negative_admin_connectors.py": 26,
    "packages/hacore/tests/test_negative_lake_cleanup.py": 26,
    "packages/hacore/tests/test_anomalies.py": 26,
    "packages/hacore/tests/test_negative_timezone_choice_db.py": 23,
    "packages/hacore/tests/test_negative_timezone_db.py": 23,
}


def shard_files(files: Collection[str], index: int, total: int) -> set[str]:
    """The test files of part ``index`` (from 0) of ``total``: the slowest first, each to
    the part with the least time so far, so each file belongs to exactly one part."""
    parts: list[set[str]] = [set() for _ in range(total)]
    seconds = [0] * total
    for file in sorted(set(files), key=lambda f: (-SLOW_FILES.get(f, 4), f)):
        least = seconds.index(min(seconds))
        parts[least].add(file)
        seconds[least] += SLOW_FILES.get(file, 4)
    return parts[index]


def _shard(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)/(\d+)", value)
    if match is None or int(match[1]) >= int(match[2]):
        raise pytest.UsageError(f"--shard {value!r}: want <index from 0>/<total>, e.g. 0/4")
    return int(match[1]), int(match[2])


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard", help="run only part INDEX/TOTAL of the test files, INDEX from 0 (CI)"
    )


def pytest_configure(config: pytest.Config) -> None:
    if (value := config.getoption("--shard")) is not None:
        _shard(value)  # a wrong value stops before the collection


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if (value := config.getoption("--shard")) is None:
        return
    # Every part collects the whole suite and keeps its own files, so all parts divide
    # the same list. A part without tests fails (pytest exit code 5).
    mine = shard_files({item.nodeid.split("::")[0] for item in items}, *_shard(value))
    keep = [item for item in items if item.nodeid.split("::")[0] in mine]
    config.hook.pytest_deselected(items=[i for i in items if i.nodeid.split("::")[0] not in mine])
    items[:] = keep
