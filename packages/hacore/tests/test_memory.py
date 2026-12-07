"""Limits of the container (ADR 125 points 3 and 5): cgroup v1 and v2, swap, DuckDB."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from hacore import memory


def files(tmp_path: Path, **content: str) -> tuple[str, str]:
    """(v2 path, v1 path) in ``tmp_path``; a missing key is a missing file."""
    root = tmp_path / str(len(list(tmp_path.iterdir())))
    root.mkdir()
    paths = []
    for name in ("v2", "v1"):
        path = root / name
        if name in content:
            path.write_text(content[name] + "\n", encoding="ascii")
        paths.append(str(path))
    return paths[0], paths[1]


def test_cgroup_v2_limit_and_max(tmp_path: Path) -> None:
    assert memory.cgroup_limit_mib(files(tmp_path, v2=str(3 * 2**30))) == 3072
    assert memory.cgroup_limit_mib(files(tmp_path, v2="max")) is None


def test_cgroup_v1_unlimited_reads_as_a_huge_number(tmp_path: Path) -> None:
    assert memory.cgroup_limit_mib(files(tmp_path, v1=str(2 * 2**30))) == 2048
    assert memory.cgroup_limit_mib(files(tmp_path, v1="9223372036854771712")) is None


def test_unexpected_content_fails_closed(tmp_path: Path) -> None:
    assert memory.cgroup_limit_mib(files(tmp_path, v2="garbage")) == 0
    assert memory.cgroup_limit_mib(files(tmp_path, v2="")) == 0
    bad = tmp_path / "bad"
    bad.write_bytes(b"\xff\xfe")
    assert memory.cgroup_limit_bytes((str(bad),)) == 0
    assert memory.swap_limited((str(bad),)) is False  # not known: the warning stays
    assert memory.cgroup_limit_shown((str(bad),)) is None  # the Overview shows none
    # ... and the caps fall to their floors.
    assert memory.capped_duckdb_limit("2GB", 0, 1024) == "128MiB"


def test_unreadable_file_fails_closed(tmp_path: Path) -> None:
    assert memory.cgroup_limit_bytes((str(tmp_path),)) == 0  # a directory: unreadable


def test_no_cgroup_means_no_limit(tmp_path: Path) -> None:
    assert memory.cgroup_limit_bytes(files(tmp_path)) is None


def test_v2_wins_over_v1(tmp_path: Path) -> None:
    assert memory.cgroup_limit_mib(files(tmp_path, v2="max", v1=str(2**30))) is None


def test_swap_limited_v2_v1_and_without_accounting(tmp_path: Path) -> None:
    assert memory.swap_limited(files(tmp_path, v2="0")) is True
    assert memory.swap_limited(files(tmp_path, v2="max")) is False
    assert memory.swap_limited(files(tmp_path, v1="9223372036854771712")) is False
    assert memory.swap_limited(files(tmp_path)) is None  # no swap accounting


def test_reserve_by_edition_and_env() -> None:
    assert memory.reserve_mib("full", {}) == 1536
    assert memory.reserve_mib("lite", {}) == 832
    assert memory.reserve_mib("full", {memory.RESERVE_ENV: "2048MiB"}) == 2048
    assert memory.reserve_mib("full", {memory.RESERVE_ENV: " "}) == 1536


def test_invalid_reserve_falls_back_to_the_default(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="hacore.memory"):
        assert memory.reserve_mib("full", {memory.RESERVE_ENV: "a lot"}) == 1536
        assert memory.reserve_mib("lite", {memory.RESERVE_ENV: "10MiB"}) == 832
    assert "not a memory size" in caplog.text


def test_duckdb_limit_capped_by_the_container(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(memory, "_reported", set())  # logged once per process
    # compose defaults: daemon 3g, DuckDB 2GB, reserve 1 GiB -> unchanged
    assert memory.capped_duckdb_limit("2GB", 3072, 1024) == "2GB"
    assert memory.capped_duckdb_limit("2GB", None, 1024) == "2GB"
    with caplog.at_level(logging.WARNING, logger="hacore.memory"):
        assert memory.capped_duckdb_limit("2GB", 2048, 1024) == "1024MiB"
    assert "lowered" in caplog.text
    assert memory.capped_duckdb_limit("2GB", 512, 1024) == "128MiB"  # floor
    assert memory.capped_duckdb_limit("not a size", 2048, 1024) == "1024MiB"
    assert memory.capped_duckdb_limit("not a size", None, 1024) == "not a size"
    # A small valid setting is never raised.
    assert memory.capped_duckdb_limit("64MB", 2048, 1024) == "64MB"
    assert memory.capped_duckdb_limit("64MB", 512, 1024) == "64MB"
    assert memory.capped_duckdb_limit("200MB", 512, 1024) == "128MiB"


def test_startup_warnings() -> None:
    assert memory.startup_warnings("full", 7800, 3072, True) == []
    low = memory.startup_warnings("full", 3900, 3072, True)
    assert len(low) == 1
    assert "8 GB" in low[0]
    assert memory.startup_warnings("lite", 3900, None, None) == []
    swap = memory.startup_warnings("full", 16000, 3072, False)
    assert len(swap) == 1
    assert "memswap_limit" in swap[0]
    # Without a limit the swap of the container does not matter.
    assert memory.startup_warnings("full", 16000, None, False) == []


def test_job_reserve_and_child_limit() -> None:
    assert memory.job_reserve_mib({}) == 1344
    assert memory.job_reserve_mib({memory.JOB_RESERVE_ENV: "1GiB"}) == 1024
    assert memory.job_reserve_mib({memory.JOB_RESERVE_ENV: "lots"}) == 1344
    assert memory.job_rss_limit_mib(3072, 512) == 2560
    assert memory.job_rss_limit_mib(512, 512) == 256  # half of the container
    for container in (64, 200, 512, 700, 1024):  # always below the container
        limit = memory.job_rss_limit_mib(container, 512)
        assert limit is not None
        assert limit < container
    assert memory.job_rss_limit_mib(None, 512) is None


def test_shown_limit(tmp_path: Path) -> None:
    assert memory.cgroup_limit_shown(files(tmp_path, v2=str(2**30))) == 2**30
    assert memory.cgroup_limit_shown(files(tmp_path, v2="max")) is None
