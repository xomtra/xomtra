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


def shard_files(files: Collection[str], index: int, total: int) -> set[str]:
    """The test files of part ``index`` (from 0) of ``total``: every ``total``-th file in
    order of name, so each file belongs to exactly one part."""
    return set(sorted(set(files))[index::total])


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
