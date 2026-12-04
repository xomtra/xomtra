"""Memory limits of the container the process runs in (ADR 125 point 3).

The limit of the cgroup is only an upper bound: the share of the host (ADR 078, 25 % of
``MemTotal``) stays as it is, and a process with a limit keeps a reserve for what is not
the analysis (the daemon, SQLMesh, other jobs). The reserves are provisional until they
are measured (ADR 125 point 7c) and can be set with ``XOMTRA_ANALYSIS_MEMORY_RESERVE``.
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
DEFAULT_RESERVE_MIB = {"full": 1024, "lite": 512}
# Below these the host is under the documented minimum of the edition (ADR 125 point 1).
# A machine sold as 8 GB shows about 7.6-7.8 GiB in MemTotal.
MIN_HOST_MIB = {"full": 7500, "lite": 3600}

_reported: set[tuple[str, int]] = set()  # lowered DuckDB limits already logged


def _read_limit(paths: Iterable[str]) -> tuple[bool, int | None]:
    """(found, bytes): the first readable file; bytes None when it sets no bound ("max"
    or a v1 number of 2^60 and more). Content that is neither fails closed: a limit of 0,
    so the budget and the DuckDB limit fall to their floors, with a warning."""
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
            return True, None
        if raw.isdigit():
            return True, int(raw)
        logger.warning("Unexpected content of %s: %r; treated as no memory", path, raw[:40])
        return True, 0
    return False, None


def cgroup_limit_bytes(paths: Iterable[str] = LIMIT_FILES) -> int | None:
    """The memory limit of this cgroup in bytes; None without a limit or a cgroup."""
    return _read_limit(paths)[1]


def cgroup_limit_mib(paths: Iterable[str] = LIMIT_FILES) -> int | None:
    limit = cgroup_limit_bytes(paths)
    return None if limit is None else limit // 2**20


def swap_limited(paths: Iterable[str] = SWAP_FILES) -> bool | None:
    """Whether the swap of this cgroup is bounded (ADR 125 point 2); None when the host
    shows no swap accounting (the limit then does not apply)."""
    found, limit = _read_limit(paths)
    if not found:
        return None
    return limit is not None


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
    try:
        mib = parse_size_mib(configured)
    except ValueError:  # unknown size: the bound, not more (fail closed)
        mib = room + 1
    if mib <= room:
        return configured
    lowered = max(room, 128)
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
