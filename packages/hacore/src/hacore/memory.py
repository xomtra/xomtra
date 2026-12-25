"""Memory limits of the container the process runs in (ADR 125 point 3).

The limit of the cgroup is only an upper bound: the share of the host (ADR 078, 25 % of
``MemTotal``) stays as it is, and a process with a limit keeps a reserve for what is not
the analysis (the daemon, SQLMesh, other jobs). The reserves are the measured memory
outside the analysis + 25 % (ADR 125 point 7c, Gate β point 3 in
docs/analysis-evaluation.md) and can be set with ``XOMTRA_ANALYSIS_MEMORY_RESERVE``.
"""

from __future__ import annotations

import dataclasses
import logging
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from hacore.analysis_window import parse_size_mib

logger = logging.getLogger(__name__)

# cgroup v2, then v1. A v1 limit without a bound reads as a huge number, not "max".
LIMIT_FILES: tuple[str, ...] = (
    "/sys/fs/cgroup/memory.max",
    "/sys/fs/cgroup/memory/memory.limit_in_bytes",
)
SWAP_FILES: tuple[str, ...] = (
    "/sys/fs/cgroup/memory.swap.max",
    "/sys/fs/cgroup/memory/memory.memsw.limit_in_bytes",
)
UNLIMITED = 2**60

RESERVE_ENV = "XOMTRA_ANALYSIS_MEMORY_RESERVE"
DEFAULT_RESERVE_MIB = {"full": 1536, "lite": 832}
# What the parent of an isolated job keeps of the container's limit (ADR 125 point 4).
JOB_RESERVE_ENV = "XOMTRA_JOB_MEMORY_RESERVE"
DEFAULT_JOB_RESERVE_MIB = 1344
# Below these the host is under the documented minimum of the edition (ADR 125 point 1).
# A machine sold as 8 GB shows about 7.6-7.8 GiB in MemTotal.
MIN_HOST_MIB = {"full": 7500, "lite": 3600}

# DuckDB in the nightly analysis (ADR 164): its own limit, and what the process needs on
# top of it (largest measured excess over the limit, 631 MiB, + 25 %, rounded up to
# 64 MiB).
ANALYSIS_DUCKDB_ENV = "XOMTRA_ANALYSIS_DUCKDB_MEMORY_LIMIT"
DEFAULT_ANALYSIS_DUCKDB = "1GiB"
ANALYSIS_OVERHEAD_MIB = 832
MIN_ANALYSIS_DUCKDB_MIB = 512

# DuckDB may spill at most half of the free disk; with less free than this, no step starts.
MIN_FREE_DISK_MIB = 2048

_reported: set[tuple[str, int]] = set()  # lowered DuckDB limits already logged


def _read_limit(paths: Iterable[str]) -> tuple[bool, int | None, bool]:
    """(found, bytes, known): the first file there; bytes None when it sets no bound
    ("max" or a v1 number of 2^60 and more). Content that is neither is not known and
    fails closed: a limit of 0, so the budget and the DuckDB limit fall to their
    floors, with a warning."""
    for path in paths:
        try:
            raw = Path(path).read_text(encoding="ascii").strip()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:  # there but unreadable
            raw = "?"
        except ValueError:  # not ASCII
            raw = "?"
        if raw == "max" or (raw.isdigit() and int(raw) >= UNLIMITED):
            return True, None, True
        if raw.isdigit():
            return True, int(raw), True
        logger.warning("Unexpected content of %s: %r; treated as no memory", path, raw[:40])
        return True, 0, False
    return False, None, True


def cgroup_limit_bytes(paths: Iterable[str] = LIMIT_FILES) -> int | None:
    """The memory limit of this cgroup in bytes; None without a limit or a cgroup."""
    return _read_limit(paths)[1]


def cgroup_limit_shown(paths: Iterable[str] = LIMIT_FILES) -> int | None:
    """The limit in bytes as the admin Overview shows it: None without a limit and for
    content that is not known (the analysis treats that as 0, the Overview not)."""
    _found, limit, known = _read_limit(paths)
    return limit if known else None


def cgroup_limit_mib(paths: Iterable[str] = LIMIT_FILES) -> int | None:
    limit = cgroup_limit_bytes(paths)
    return None if limit is None else limit // 2**20


def swap_limited(paths: Iterable[str] = SWAP_FILES) -> bool | None:
    """Whether the swap of this cgroup is bounded (ADR 125 point 2); None when the host
    shows no swap accounting (the limit then does not apply)."""
    found, limit, known = _read_limit(paths)
    if not found:
        return None
    # Unknown content is not a bound: the warning of point 5 stays on.
    return known and limit is not None


def reserve_mib(edition: str, env: Mapping[str, str] | None = None) -> int:
    """The reserve a process with a limit keeps for what is not the analysis."""
    default = DEFAULT_RESERVE_MIB.get(str(edition).lower(), DEFAULT_RESERVE_MIB["lite"])
    value = ((os.environ if env is None else env).get(RESERVE_ENV) or "").strip()
    if not value:
        return default
    try:
        return parse_size_mib(value)
    except ValueError:
        # A typo must not stop every nightly job: the default, and say so.
        logger.warning("%s=%r is not a memory size; using %s MiB", RESERVE_ENV, value, default)
        return default


def headroom_mib(cgroup_mib: int | None, reserve: int) -> int | None:
    """What the limit leaves after the reserve; None without a limit."""
    if cgroup_mib is None:
        return None
    return max(cgroup_mib - reserve, 0)


def capped_duckdb_limit(configured: str, cgroup_mib: int | None, reserve: int) -> str:
    """The DuckDB ``memory_limit`` with the limit of the container as an upper bound:
    min(configured, limit - reserve), but never below 128 MiB (DuckDB needs some memory
    to start). The configured value is returned as it is when nothing lowers it, so the
    setting a user wrote stays readable in the logs."""
    room = headroom_mib(cgroup_mib, reserve)
    if room is None:
        return configured
    bound = max(room, 128)
    try:
        mib: float = parse_size_mib(configured, minimum=0)
    except ValueError:  # unknown size: the bound, not more (fail closed)
        mib = float("inf")
    if mib <= bound:  # within the bound, or a small setting: never raised
        return configured
    lowered = bound
    if (configured, lowered) in _reported:
        return f"{lowered}MiB"
    _reported.add((configured, lowered))
    logger.warning(
        "DuckDB memory limit lowered from %s to %sMiB: the container has %s MiB and keeps "
        "%s MiB for the rest (ADR 125)",
        configured,
        lowered,
        cgroup_mib,
        reserve,
    )
    return f"{lowered}MiB"


def cap_lake_settings[S](settings: S, edition: str) -> S:
    """Lake settings of a job process with the DuckDB ``memory_limit`` at most the limit
    of this container less the reserve of the edition (ADR 125 point 3). Used by the
    jobs only (analysis, SQLMesh), not by the MCP server or the stream, whose limits keep
    their own ratio."""
    configured: Any = getattr(settings, "memory_limit")  # noqa: B009 - generic dataclass
    capped = capped_duckdb_limit(configured, cgroup_limit_mib(), reserve_mib(edition))
    if capped == configured:
        return settings
    return dataclasses.replace(settings, memory_limit=capped)  # type: ignore[type-var]


class AnalysisMemoryError(RuntimeError):
    """The container's limit is too small for the nightly analysis (ADR 164 point 4)."""


def _size_mib(value: str) -> float:
    """Unknown sizes count as unlimited, so that any bound applies (fail closed)."""
    try:
        return parse_size_mib(value, minimum=0)
    except ValueError:
        return float("inf")


def analysis_duckdb_limit(general: str, own: str, process_mib: int | None) -> str:
    """The DuckDB ``memory_limit`` of the nightly analysis (ADR 164 points 1 and 4): its
    own setting, never above the ``general`` one and, when the process has a limit, at
    most that limit less :data:`ANALYSIS_OVERHEAD_MIB`. A value that nothing lowers is
    returned as it was written; one that is not a size gives the default, not more."""
    if _size_mib(own) == float("inf"):
        logger.warning(
            "%s=%r is not a memory size; using %s",
            ANALYSIS_DUCKDB_ENV,
            own,
            DEFAULT_ANALYSIS_DUCKDB,
        )
        own = DEFAULT_ANALYSIS_DUCKDB
    chosen = min(own, general, key=_size_mib)
    if process_mib is None:
        return chosen
    room = process_mib - ANALYSIS_OVERHEAD_MIB
    if room < MIN_ANALYSIS_DUCKDB_MIB:
        raise AnalysisMemoryError(
            f"the nightly analysis does not run: its process may use {process_mib} MiB, but "
            f"needs {MIN_ANALYSIS_DUCKDB_MIB + ANALYSIS_OVERHEAD_MIB} MiB; raise the memory "
            "limit of the container (XOMTRA_DAGSTER_MEM_LIMIT, at least 2688m)"
        )
    if _size_mib(chosen) <= room:
        return chosen
    if (f"analysis {chosen}", room) in _reported:  # every step asks
        return f"{room}MiB"
    _reported.add((f"analysis {chosen}", room))
    logger.warning(
        "DuckDB memory limit of the nightly analysis lowered from %s to %sMiB: its process "
        "may use %s MiB and keeps %s MiB for the rest (ADR 164)",
        chosen,
        room,
        process_mib,
        ANALYSIS_OVERHEAD_MIB,
    )
    return f"{room}MiB"


def retry_duckdb_limit(
    used: str, *, duckdb_ran_out: bool, most: str, process_mib: int | None
) -> str | None:
    """The DuckDB limit for the one retry of a step that ran out of memory (ADR 164 point
    5), None when no other limit can help. The process was over its limit: three quarters
    of ``used``, at least the minimum. DuckDB itself ran out: half more, at most what the
    process leaves and never above ``most``, the user's own setting."""
    before = _size_mib(used)
    if not duckdb_ran_out:
        lower = max(int(before * 0.75) // 64 * 64, MIN_ANALYSIS_DUCKDB_MIB)
        return f"{lower}MiB" if lower < before else None
    room = float("inf") if process_mib is None else process_mib - ANALYSIS_OVERHEAD_MIB
    higher = int(min(before * 1.5, room, _size_mib(most)))
    return f"{higher}MiB" if higher > before else None


class AnalysisDiskError(RuntimeError):
    """Too little free disk for a step of the nightly analysis (ADR 164 point 7)."""


def temp_size_limit(configured: str, free_mib: int) -> str:
    """How much DuckDB may spill in a step of the nightly analysis."""
    if free_mib < MIN_FREE_DISK_MIB:
        raise AnalysisDiskError(
            f"the step of the nightly analysis does not run: {free_mib} MiB free on the disk "
            f"of the temporary files, it needs {MIN_FREE_DISK_MIB} MiB"
        )
    half = free_mib // 2
    return configured if _size_mib(configured) <= half else f"{half}MiB"


def startup_warnings(
    edition: str,
    ram_mib: int | None,
    cgroup_mib: int | None,
    swap_bounded: bool | None,
) -> list[str]:
    """What the start of a job process reports (ADR 125 point 5): only its own cgroup and
    the host, never other containers."""
    out = []
    minimum = MIN_HOST_MIB.get(str(edition).lower())
    if ram_mib is not None and minimum is not None and ram_mib < minimum:
        need = "8 GB" if str(edition).lower() == "full" else "4 GB"
        out.append(
            f"the host has {ram_mib} MiB RAM, below the {need} this edition needs; "
            "the nightly analysis may run out of memory"
        )
    if cgroup_mib is not None and swap_bounded is False:
        out.append(
            "the swap of this container is not limited (memswap_limit): above its memory "
            "limit it swaps instead of stopping the run"
        )
    return out


def job_reserve_mib(env: Mapping[str, str] | None = None) -> int:
    """The reserve the parent of an isolated job keeps (ADR 125 point 4)."""
    value = ((os.environ if env is None else env).get(JOB_RESERVE_ENV) or "").strip()
    if not value:
        return DEFAULT_JOB_RESERVE_MIB
    try:
        return parse_size_mib(value)
    except ValueError:
        logger.warning(
            "%s=%r is not a memory size; using %s MiB",
            JOB_RESERVE_ENV,
            value,
            DEFAULT_JOB_RESERVE_MIB,
        )
        return DEFAULT_JOB_RESERVE_MIB


def job_rss_limit_mib(cgroup_mib: int | None, reserve: int) -> int | None:
    """The limit of an isolated job's child: the container's limit less the reserve,
    but at least half of the limit, so a small container never lets the child reach the
    container's own limit; None without a limit (nothing to protect, only measured)."""
    if cgroup_mib is None:
        return None
    return max(cgroup_mib - reserve, cgroup_mib // 2)
