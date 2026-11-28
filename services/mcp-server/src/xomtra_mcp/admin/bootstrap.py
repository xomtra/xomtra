"""One-time codes of the admin GUI (ADR 098 N4).

* ``setup``: the setup link before Home Assistant is connected (ADR 077);
* ``admin``: the first admin of xomtra with Entra ID (ADR 097 B3), or a new one after
  the last admin lost access (``xomtra-admin setup-link --force``).

A code has 160 random bits. Only its SHA-256 hash is stored, in ``access.bootstrap`` of
the audit database; it is valid for 24 hours and used up by its first use. Codes are
issued by ``xomtra-admin setup-link`` in the admin container (whoever can run it owns
the server) and, while nothing is set up yet, at the start of the admin GUI into its log.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, Protocol

type Purpose = Literal["setup", "admin"]
SETUP: Final = "setup"
ADMIN: Final = "admin"
VALID_HOURS = 24


class BootstrapError(RuntimeError):
    """The store of one-time codes is unavailable."""


def new_code() -> str:
    """32 characters [A-Z2-7] (160 bits), in groups of four for reading off a terminal."""
    raw = base64.b32encode(secrets.token_bytes(20)).decode()
    return "-".join(raw[i : i + 4] for i in range(0, len(raw), 4))


def _normalized(code: str) -> str:
    return "".join(code.split()).replace("-", "").upper()


def code_hash(code: str) -> bytes:
    return hashlib.sha256(_normalized(code).encode()).digest()


def plausible(code: str) -> bool:
    """Shape of a code (checked before the database is asked)."""
    text = _normalized(code)
    return len(text) == 32 and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567" for c in text)


class BootstrapStore(Protocol):
    def issue(self, purpose: Purpose, hours: int = VALID_HOURS) -> str: ...

    def valid(self, code: str, purpose: Purpose) -> bool: ...

    def use(self, code: str, purpose: Purpose, used_by: str | None) -> bool: ...


@dataclass
class _Row:
    purpose: str
    expires_at: datetime
    used_at: datetime | None = None
    used_by: str | None = None


@dataclass
class MemoryBootstrapStore:
    """In-memory store (tests, local development)."""

    rows: dict[bytes, _Row] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def issue(self, purpose: Purpose, hours: int = VALID_HOURS) -> str:
        code = new_code()
        with self._lock:
            self.rows[code_hash(code)] = _Row(purpose, datetime.now(UTC) + timedelta(hours=hours))
        return code

    def _open(self, code: str, purpose: Purpose) -> _Row | None:
        row = self.rows.get(code_hash(code)) if plausible(code) else None
        if row is None or row.purpose != purpose or row.used_at is not None:
            return None
        return row if row.expires_at > datetime.now(UTC) else None

    def valid(self, code: str, purpose: Purpose) -> bool:
        with self._lock:
            return self._open(code, purpose) is not None

    def use(self, code: str, purpose: Purpose, used_by: str | None) -> bool:
        with self._lock:
            row = self._open(code, purpose)
            if row is None:
                return False
            row.used_at, row.used_by = datetime.now(UTC), used_by
            return True


class PostgresBootstrapStore:
    """``access.bootstrap`` (the admin GUI's role: SELECT, INSERT, UPDATE of the use)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._lock = threading.Lock()

    def _run(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        import psycopg2  # noqa: PLC0415 - only needed with the database store

        with self._lock:
            try:
                with psycopg2.connect(self._dsn, connect_timeout=5) as conn, conn.cursor() as cur:
                    cur.execute(sql, params)
                    return list(cur.fetchall()) if cur.description else []
            except psycopg2.Error as err:
                raise BootstrapError("One-time codes are unavailable") from err

    def issue(self, purpose: Purpose, hours: int = VALID_HOURS) -> str:
        code = new_code()
        self._run(
            "INSERT INTO access.bootstrap (code_hash, purpose, expires_at) "
            "VALUES (%s, %s, now() + make_interval(hours => %s))",
            (code_hash(code), purpose, hours),
        )
        return code

    def valid(self, code: str, purpose: Purpose) -> bool:
        if not plausible(code):
            return False
        rows = self._run(
            "SELECT 1 FROM access.bootstrap WHERE code_hash = %s AND purpose = %s "
            "AND used_at IS NULL AND expires_at > now()",
            (code_hash(code), purpose),
        )
        return bool(rows)

    def use(self, code: str, purpose: Purpose, used_by: str | None) -> bool:
        if not plausible(code):
            return False
        rows = self._run(
            "UPDATE access.bootstrap SET used_at = now(), used_by = %s WHERE code_hash = %s "
            "AND purpose = %s AND used_at IS NULL AND expires_at > now() RETURNING id",
            ((used_by or "")[:200] or None, code_hash(code), purpose),
        )
        return bool(rows)
