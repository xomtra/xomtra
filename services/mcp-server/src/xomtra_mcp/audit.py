"""Audit of every MCP tool call (ADR 040).

Each call, allowed or denied, becomes one record: who (subject: Entra object id, Home
Assistant user id or personal token id; username, roles, identity provider, OAuth
client), what (tool and arguments), the policy decision, the outcome, the number of rows
returned and the duration. Records go to

* the log as one JSON line (``xomtra.audit`` logger, collected with ``docker logs``;
  exported to Wazuh in phase 2), and
* the Postgres table ``audit.tool_call`` (database ``XOMTRA_AUDIT_PG_DB``), where the
  MCP server's role may only INSERT.

Writing is fail-closed: if the record cannot be stored, the caller gets an error
instead of the result.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

logger = logging.getLogger("xomtra.audit")

MAX_ARGUMENT_CHARS = 8_000

Decision = Literal["allowed", "denied"]
Outcome = Literal["ok", "denied", "error"]


@dataclass(slots=True)
class AuditRecord:
    tool: str
    decision: Decision
    outcome: Outcome
    arguments: dict[str, Any] = field(default_factory=dict)
    subject: str | None = None
    username: str | None = None
    roles: list[str] = field(default_factory=list)
    client_id: str | None = None
    idp: str | None = None
    error: str | None = None
    row_count: int | None = None
    duration_ms: int | None = None
    ts: datetime = field(default_factory=lambda: datetime.now(UTC))


def clip_arguments(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Arguments as stored: long strings shortened, the whole record bounded."""
    out: dict[str, Any] = {}
    for key, value in (arguments or {}).items():
        if isinstance(value, str) and len(value) > MAX_ARGUMENT_CHARS:
            out[str(key)] = value[:MAX_ARGUMENT_CHARS] + "…"
        else:
            out[str(key)] = value
    text = json.dumps(out, default=str)
    if len(text) > 2 * MAX_ARGUMENT_CHARS:
        return {"_truncated": text[: 2 * MAX_ARGUMENT_CHARS]}
    return out


# What Postgres does not store in text or jsonb: NUL and half of a surrogate pair.
_UNSTORABLE = re.compile("[\\x00\\ud800-\\udfff]")
# The same as JSON escapes. Escaped backslashes and whole pairs match first and stay.
_UNSTORABLE_JSON = re.compile(
    r"(\\\\|\\ud[89ab][0-9a-f]{2}\\ud[c-f][0-9a-f]{2})|\\u0000|\\ud[89a-f][0-9a-f]{2}"
)


def storable_text(value: str | None) -> str | None:
    """``value`` with every character Postgres refuses replaced by U+FFFD: a caller must
    not be able to keep a call out of the audit with one of them."""
    return None if value is None else _UNSTORABLE.sub("\ufffd", value)


def storable_json(value: Any) -> str:
    """JSON of ``value`` that jsonb accepts: also NaN and Infinity as strings."""
    try:
        text = json.dumps(value, default=str, allow_nan=False)
    except ValueError:
        text = json.dumps(json.loads(json.dumps(value, default=str), parse_constant=str))
    return _UNSTORABLE_JSON.sub(lambda m: m[1] or "\\ufffd", text)


class AuditError(RuntimeError):
    """The audit record could not be stored."""


class AuditSink(Protocol):
    async def write(self, record: AuditRecord) -> None: ...


class LogAuditSink:
    """JSON line per call; always on, also in front of the database sink."""

    async def write(self, record: AuditRecord) -> None:
        data = asdict(record)
        data["ts"] = record.ts.isoformat()
        line = json.dumps(data, default=str, ensure_ascii=False)
        # Half of a surrogate pair cannot be written as UTF-8 and would lose the line.
        logger.info(line.encode("utf-8", "backslashreplace").decode("utf-8"))


class MemoryAuditSink(LogAuditSink):
    """Keeps records in memory (tests, local development)."""

    def __init__(self) -> None:
        self.records: list[AuditRecord] = []

    async def write(self, record: AuditRecord) -> None:
        await super().write(record)
        self.records.append(record)


INSERT_SQL = """
INSERT INTO audit.tool_call
  (ts, subject, username, roles, client_id, idp, tool, arguments, decision, outcome, error,
   row_count, duration_ms)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)
"""


PURGE_INTERVAL_SECONDS = 24 * 3600


class PostgresAuditSink(LogAuditSink):
    """INSERT-only writer to ``audit.tool_call`` (psycopg2, one connection, serialised).

    Once a day (on the first write after start, then every 24 h) it also calls
    ``audit.purge_expired()``, which deletes only records older than the retention set in
    the database; a failed purge is logged and never fails the call.
    """

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._conn: Any = None
        self._lock = threading.Lock()
        self._last_purge: float | None = None
        # A thread of its own: queries (also cancelled ones, until their time limit) fill
        # the shared pool, and a record must not wait behind them.
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="xomtra-audit")

    def _purge_if_due(self) -> None:
        import psycopg2  # noqa: PLC0415

        now = time.monotonic()
        if self._last_purge is not None and now - self._last_purge < PURGE_INTERVAL_SECONDS:
            return
        self._last_purge = now
        try:
            with self._conn.cursor() as cur:
                cur.execute("SELECT audit.purge_expired()")
                row = cur.fetchone()
        except psycopg2.Error:
            logger.warning("Audit retention purge failed", exc_info=True)
            return
        if row and row[0]:
            logger.info("Audit retention: purged %d expired records", row[0])

    def _insert(self, record: AuditRecord) -> None:
        import psycopg2  # noqa: PLC0415 - only needed when the database sink is used

        with self._lock:
            for attempt in (1, 2):
                try:
                    if self._conn is None or self._conn.closed:
                        self._conn = psycopg2.connect(self._dsn, connect_timeout=5)
                        self._conn.autocommit = True
                    with self._conn.cursor() as cur:
                        cur.execute(
                            INSERT_SQL,
                            (
                                record.ts,
                                storable_text(record.subject),
                                storable_text(record.username),
                                [storable_text(r) for r in record.roles],
                                storable_text(record.client_id),
                                storable_text(record.idp),
                                storable_text(record.tool),
                                storable_json(record.arguments),
                                record.decision,
                                record.outcome,
                                storable_text(record.error),
                                record.row_count,
                                record.duration_ms,
                            ),
                        )
                except psycopg2.Error as err:
                    self._conn = None
                    if attempt == 2:
                        raise AuditError("Audit database unavailable") from err
                else:
                    self._purge_if_due()
                    return

    async def write(self, record: AuditRecord) -> None:
        await super().write(record)
        try:
            await asyncio.get_running_loop().run_in_executor(self._pool, self._insert, record)
        except AuditError:
            logger.exception("Audit record not stored")
            raise
