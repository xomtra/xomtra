"""Run a heavy job in a child process and measure its peak memory (ADR 078 point 4).

The nightly analysis (correlations, anomalies) holds NumPy arrays that grow with the
number of series and the window. In the built-in worker it used to run in a thread of
the process that also runs the live stream, so running out of memory took the stream
down with it. :func:`run_isolated` runs the job in a fresh process (``spawn``: no copy
of the stream's threads, locks or connections) and returns its result together with
the peak resident memory of the child (``VmHWM``, read by the parent while it runs and
by the child itself at the end).

The peak is sampled every ``POLL_SECONDS`` while the child runs and read by the child
when it finishes; after a kill it can miss the last second. Not ``ru_maxrss``: it keeps
the peak of the worker across fork and exec, so the child would report the worker's
memory.

The job can hand over the result of each finished step with :func:`report_step`, so that a
retry need not repeat it (ADR 164 point 5).

The job names its current step with :func:`set_phase` (shared memory, so the parent
knows it also after a kill), so the retry starts at that step. The parent also keeps the
peak resident memory of each step (``phase_peaks_mib``, ADR 125 point 4), sampled every
``POLL_SECONDS``, so it can miss a spike shorter than that.

When the child dies (``MemoryError``, the kernel's OOM killer, any signal), the parent
raises :class:`IsolatedJobError`; the worker records the run as failed and the stream
keeps running.

``rss_limit_mib`` is the memory budget of ADR 078 (point 1b): the parent stops the
child once its resident memory passes the limit. The parent watches the resident set
and does not set ``RLIMIT_AS``: DuckDB reserves far more address space than it uses, so
an address-space limit would fail healthy runs. Without a limit (the default) nothing
is stopped, only measured.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import os
import resource
import sys
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import duckdb

logger = logging.getLogger(__name__)

POLL_SECONDS = 1.0
PHASE_BYTES = 32
_phase: Any = None  # the shared buffer, in the child only
_conn: Connection | None = None  # the pipe to the parent, in the child only
STEP = "step"  # a message with the result of one step, before the final one
# The child finished, but its result has not arrived: wait this long before giving up.
RESULT_GRACE_SECONDS = 30.0


class IsolatedJobError(RuntimeError):
    """The child failed; ``out_of_memory`` when memory was the reason, ``duckdb_memory``
    when it was the limit of DuckDB, not of the process. ``steps``: what finished before."""

    def __init__(
        self,
        message: str,
        *,
        peak_rss_mib: float | None,
        out_of_memory: bool,
        phase: str | None = None,
        phase_peaks_mib: dict[str, int] | None = None,
        duckdb_memory: bool = False,
        steps: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.peak_rss_mib = peak_rss_mib
        self.out_of_memory = out_of_memory
        self.phase = phase  # the step the job was in, None when it named none
        self.phase_peaks_mib = phase_peaks_mib or {}
        self.duckdb_memory = duckdb_memory
        self.steps = steps or {}


@dataclass(frozen=True, slots=True)
class IsolatedResult:
    result: Any
    peak_rss_mib: float | None
    phase_peaks_mib: dict[str, int] = field(default_factory=dict)


def _status_kib(pid: int, field: str) -> int | None:
    """``VmRSS`` / ``VmHWM`` of a process in KiB, None where /proc is not available."""
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="ascii")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1])
    return None


def _maxrss_mib() -> float:
    """Peak of this process: ``VmHWM``; ``ru_maxrss`` only without /proc (macOS)."""
    hwm = _status_kib(os.getpid(), "VmHWM")
    if hwm is not None:
        return hwm / 1024
    # ru_maxrss is in KiB on Linux and in bytes on macOS.
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return raw / (1024 * 1024) if sys.platform == "darwin" else raw / 1024


def set_phase(name: str) -> None:
    """Name the step the job is in (in the child; elsewhere it does nothing)."""
    if _phase is not None:
        _phase.value = name.encode("ascii", "replace")[: PHASE_BYTES - 1]


def report_step(name: str, result: Any) -> None:
    """Hand the result of a finished step to the parent (in the child; elsewhere nothing)."""
    if _conn is not None:
        _conn.send((STEP, (name, result), 0.0))


def _duckdb_memory(err: BaseException) -> bool:
    """Whether DuckDB reached its memory limit. It raises the same exception when its
    temporary files reached theirs; that is the disk, which another limit does not help."""
    return isinstance(err, duckdb.OutOfMemoryException) and "max_temp_directory_size" not in str(
        err
    )


def _read_phase(buffer: Any) -> str | None:
    return buffer.value.decode("ascii") or None


def _child(
    conn: Connection, fn: Callable[..., Any], args: tuple[Any, ...], phase: Any = None
) -> None:
    global _phase, _conn  # noqa: PLW0603 - one job per child process
    _phase = phase
    _conn = conn
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        conn.send(("ok", fn(*args), _maxrss_mib()))
    except MemoryError:
        conn.send(("memory", "MemoryError", _maxrss_mib()))
    except BaseException as err:  # everything goes back to the parent, also a result
        detail = "".join(traceback.format_exception_only(type(err), err)).strip()
        logger.exception("Isolated job failed")
        conn.send(("duckdb" if _duckdb_memory(err) else "error", detail, _maxrss_mib()))
    finally:
        conn.close()


def _receive(
    conn: Connection, steps: dict[str, Any], timeout: float = 0
) -> tuple[bool, tuple[str, Any, float] | None]:
    """(ended, final message) of what arrives within ``timeout``; the results of steps go
    to ``steps``. Ended without a message: the child closed the pipe."""
    while conn.poll(timeout):
        try:
            message = conn.recv()
        except EOFError:
            return True, None
        if message[0] != STEP:
            return True, message
        name, result = message[1]
        steps[name] = result
        timeout = 0
    return False, None


def _watch(
    proc: Any,
    conn: Connection,
    rss_limit_mib: float | None,
    poll_seconds: float,
    *,
    phase: Any = None,
    phase_peaks: dict[str, int] | None = None,
    steps: dict[str, Any] | None = None,
) -> tuple[tuple[str, Any, float] | None, int, bool]:
    """Wait for the child's message; (message, peak VmHWM in KiB, stopped for memory).
    ``phase_peaks`` gets the peak resident memory (KiB) of each step it saw, ``steps`` the
    results the job handed over."""
    steps = {} if steps is None else steps
    pid = int(proc.pid)
    peak_kib = 0
    while True:
        hwm = _status_kib(pid, "VmHWM")
        if hwm is not None:
            peak_kib = max(peak_kib, hwm)
        rss = _status_kib(pid, "VmRSS")
        step = _read_phase(phase) if phase is not None else None
        if rss is not None and step is not None and phase_peaks is not None:
            phase_peaks[step] = max(phase_peaks.get(step, 0), rss)
        ended, message = _receive(conn, steps)
        if ended:  # a finished result wins over the limit
            return message, peak_kib, False
        if rss is not None and rss_limit_mib is not None and rss / 1024 > rss_limit_mib:
            logger.error(
                "Analysis process uses %.0f MiB, over the limit of %.0f MiB: stopped",
                rss / 1024,
                rss_limit_mib,
            )
            proc.kill()
            return None, peak_kib, True
        ended, message = _receive(conn, steps, poll_seconds)
        if ended:
            return message, peak_kib, False
        if not proc.is_alive():
            # Ended without a message (killed); pick up one sent just before.
            return _receive(conn, steps)[1], peak_kib, False


def run_isolated(
    fn: Callable[..., Any],
    *args: Any,
    rss_limit_mib: float | None = None,
    poll_seconds: float = POLL_SECONDS,
) -> IsolatedResult:
    """``fn(*args)`` in a child process; ``fn``, ``args`` and the result must pickle."""
    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    phase = ctx.Array("c", PHASE_BYTES, lock=False)
    proc = ctx.Process(target=_child, args=(child, fn, args, phase), name="xomtra-analysis")
    phase_kib: dict[str, int] = {}
    steps: dict[str, Any] = {}
    try:
        proc.start()
    except BaseException:
        parent.close()
        raise
    finally:
        child.close()
    try:
        message, peak_kib, stopped_for_memory = _watch(
            proc,
            parent,
            rss_limit_mib,
            poll_seconds,
            phase=phase,
            phase_peaks=phase_kib,
            steps=steps,
        )
        proc.join(RESULT_GRACE_SECONDS)
    finally:
        # Also when watching failed: no analysis keeps running without its parent.
        if proc.is_alive():
            proc.kill()
            proc.join()
        parent.close()

    peak = max(peak_kib / 1024, message[2] if message else 0.0) or None
    step = _read_phase(phase)
    peaks = {name: round(kib / 1024) for name, kib in phase_kib.items()}
    if stopped_for_memory:
        raise IsolatedJobError(
            f"analysis stopped over the memory limit of {rss_limit_mib:.0f} MiB",
            peak_rss_mib=peak,
            out_of_memory=True,
            phase=step,
            phase_peaks_mib=peaks,
            steps=steps,
        )
    if message is None:
        code = proc.exitcode
        # -9: SIGKILL, in practice the kernel's OOM killer.
        raise IsolatedJobError(
            f"analysis process ended without a result (exit code {code})",
            peak_rss_mib=peak,
            out_of_memory=code == -9,
            phase=step,
            phase_peaks_mib=peaks,
            steps=steps,
        )
    kind, payload, _ = message
    if kind == "ok":
        return IsolatedResult(payload, peak, peaks)
    if kind == "memory":
        raise IsolatedJobError(
            "analysis ran out of memory (MemoryError)",
            peak_rss_mib=peak,
            out_of_memory=True,
            phase=step,
            phase_peaks_mib=peaks,
            steps=steps,
        )
    raise IsolatedJobError(
        str(payload),
        peak_rss_mib=peak,
        out_of_memory=kind == "duckdb",
        phase=step,
        phase_peaks_mib=peaks,
        duckdb_memory=kind == "duckdb",
        steps=steps,
    )
