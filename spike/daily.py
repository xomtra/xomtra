"""The daily run: delete what is too old, then pull each dataset and store it (ADR 137, 140).

Deleting comes first and does not depend on a source: a pull that fails or never ends must not
keep old data. A dataset that fails does not stop the others, and the run says so at the end.
Only the rehearsal on synthetic data starts this (``rehearsal.py``). For a real source the list
of jobs is made where the approved reports are kept.
"""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

import duckdb

from spike.common import store
from spike.common.contract import ContractError, Dataset
from spike.common.source import Pull, SourceError
from spike.common.store import Keep, Stored, StoreError, Written

log = logging.getLogger("xomtra.spike.daily")


class Connector(Protocol):
    def pull(self, dataset: Dataset) -> Pull: ...


@dataclass(frozen=True)
class Job:
    connector: Connector
    stored: Stored


@dataclass
class Report:
    deleted: dict[str, int] = field(default_factory=dict)
    written: dict[str, Written] = field(default_factory=dict)
    unknown_columns: dict[str, list[str]] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failed


def reason(error: Exception) -> str:
    """Only our own errors promise to hold no value of a source and no secret."""
    own = isinstance(error, SourceError | StoreError | ContractError)
    return str(error) if own else f"unexpected {type(error).__name__}"


def daily(
    con: duckdb.DuckDBPyConnection,
    jobs: Sequence[Job],
    clock: Callable[[], datetime],
    *,
    keep: Keep | None = None,
) -> Report:
    names = [f"{job.stored.source}.{job.stored.dataset.name}" for job in jobs]
    if len(set(names)) != len(names):
        raise ValueError("a dataset is on the list twice")
    now, report = clock(), Report()
    if now.tzinfo is None:
        raise ValueError("the clock has no zone")
    try:
        report.deleted = store.expire(con, [job.stored for job in jobs], now, keep=keep)
        log.info("deleted rows: %s", report.deleted)
    except Exception as error:
        # Pull all the same: some of it, like a free capacity, cannot be asked for later.
        report.failed["retention"] = reason(error)
        log.error("old rows are not deleted: %s", reason(error))  # noqa: TRY400 (it quotes data)
    for name, job in zip(names, jobs, strict=True):
        try:
            at = clock()
            pull = job.connector.pull(job.stored.dataset)
            if pull.unknown_columns:
                report.unknown_columns[name] = pull.unknown_columns
            report.written[name] = store.write(con, job.stored, pull.rows, at, keep=keep)
            log.info("%s: %s", name, report.written[name])
        except Exception as error:
            report.failed[name] = reason(error)
            log.error("%s is not stored: %s", name, reason(error))  # noqa: TRY400
    return report
