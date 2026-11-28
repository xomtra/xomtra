"""What the role xomtra.Reader does not see, set in the admin GUI (ADR 097).

The packaged policy (``policy.yaml``) gives the defaults: hidden entity patterns and the
hidden column ``states.attributes``. An admin of xomtra can change them on the admin page
*Hidden from Reader*: hide or show whole domains, hide or show single entities
(exceptions) and the state attributes. Every change is a new row of
``access.role_grant_change`` in the audit database (who, when, why); a row without a
value goes back to the defaults. The admin GUI's role may SELECT and INSERT; the MCP
server's role may only call ``access.role_grants()`` (SECURITY DEFINER), which returns
the latest value, and reads it at most every 30 seconds.

The tools of a role stay in the policy file. The table is keyed by role so that further
roles can get the same setting later (ADR 097); today only xomtra.Reader has a page.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from xomtra_mcp.data import KNOWN_VIEWS

logger = logging.getLogger(__name__)

ROLE = "xomtra.Reader"
FORMAT = 1
# Upper bounds of one setting (patterns are inlined into every view of every call).
MAX_PATTERNS = 300
MAX_ALLOW = 300
REASON_MAX = 200
# Row limit of one call: the Reader may get at most what the policy allows any role.
MIN_ROWS = 10
MAX_ROWS = 10_000
# Same alphabet as the policy's entity patterns (they are inlined into SQL).
PATTERN = re.compile(r"^[a-z0-9_.*?]{1,255}$")
ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
DOMAIN_PATTERN = re.compile(r"^([a-z0-9_]+)\.\*$")


class ReaderFilterError(ValueError):
    """A setting is invalid."""


class ReaderFilterStoreError(RuntimeError):
    """The store is unavailable."""


@dataclass(frozen=True, slots=True)
class ReaderFilter:
    """Hidden entity patterns, visible exceptions and whether attributes are hidden."""

    deny: tuple[str, ...] = ()
    allow: tuple[str, ...] = ()
    hide_attributes: bool = True
    # None: as in the policy file.
    views: tuple[str, ...] | None = None
    max_rows: int | None = None
    # Domains the admin saw when saving (the page marks domains added since).
    known_domains: tuple[str, ...] | None = None

    @classmethod
    def build(  # noqa: PLR0917 - one argument per part of the setting
        cls,
        deny: Any,
        allow: Any = (),
        hide_attributes: Any = True,
        views: Any = None,
        max_rows: Any = None,
        known_domains: Any = None,
    ) -> ReaderFilter:
        deny_list = sorted({str(p).strip() for p in deny or [] if str(p).strip()})
        allow_list = sorted({str(a).strip() for a in allow or [] if str(a).strip()})
        bad = [p for p in deny_list if not PATTERN.match(p)]
        if bad:
            raise ReaderFilterError(f"invalid entity patterns {bad[:5]}")
        bad = [a for a in allow_list if not ENTITY_ID.match(a)]
        if bad:
            raise ReaderFilterError(f"invalid entity ids {bad[:5]}")
        if len(deny_list) > MAX_PATTERNS or len(allow_list) > MAX_ALLOW:
            raise ReaderFilterError("too many hidden entities or exceptions")
        view_list: tuple[str, ...] | None = None
        if views is not None:
            view_list = tuple(sorted({str(v) for v in views}))
            bad = [v for v in view_list if v not in KNOWN_VIEWS]
            if bad:
                raise ReaderFilterError(f"unknown views {bad[:5]}")
        rows: int | None = None
        if max_rows is not None:
            try:
                rows = int(max_rows)
            except (TypeError, ValueError) as err:
                raise ReaderFilterError("row limit must be a number") from err
            if not MIN_ROWS <= rows <= MAX_ROWS:
                raise ReaderFilterError(f"row limit must be {MIN_ROWS}..{MAX_ROWS}")
        # An entity both hidden and shown on its own is shown: the exception wins.
        known: tuple[str, ...] | None = None
        if known_domains is not None:
            known = tuple(sorted({str(d) for d in known_domains}))
            if len(known) > MAX_PATTERNS or any(not DOMAIN_PATTERN.match(f"{d}.*") for d in known):
                raise ReaderFilterError("invalid list of known domains")
        return cls(
            tuple(deny_list), tuple(allow_list), bool(hide_attributes), view_list, rows, known
        )

    @classmethod
    def from_json(cls, value: Any) -> ReaderFilter:
        data = json.loads(value) if isinstance(value, str) else value
        if not isinstance(data, dict):
            raise ReaderFilterError("expected an object")
        return cls.build(
            data.get("deny"),
            data.get("allow"),
            data.get("hide_attributes", True),
            data.get("views"),
            data.get("max_rows"),
            data.get("known_domains"),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "format": FORMAT,
            "deny": list(self.deny),
            "allow": list(self.allow),
            "hide_attributes": self.hide_attributes,
            "views": None if self.views is None else list(self.views),
            "max_rows": self.max_rows,
            "known_domains": None if self.known_domains is None else list(self.known_domains),
        }

    # ---- the parts the admin page shows -------------------------------------------

    @property
    def domains(self) -> tuple[str, ...]:
        """Domains hidden as a whole (``domain.*``)."""
        return tuple(m.group(1) for p in self.deny if (m := DOMAIN_PATTERN.match(p)))

    @property
    def patterns(self) -> tuple[str, ...]:
        """Other patterns with wildcards (e.g. ``*_location``)."""
        return tuple(p for p in self.deny if not DOMAIN_PATTERN.match(p) and not ENTITY_ID.match(p))

    @property
    def entities(self) -> tuple[str, ...]:
        """Single hidden entities (exceptions that hide)."""
        return tuple(p for p in self.deny if ENTITY_ID.match(p))


@dataclass(frozen=True, slots=True)
class Change:
    value: ReaderFilter | None  # None: back to the defaults of the policy
    changed_at: datetime
    changed_by: str | None
    reason: str | None


class ReaderFilterStore(Protocol):
    def current(self) -> ReaderFilter | None: ...

    def history(self, limit: int = 20) -> list[Change]: ...

    def save(self, value: ReaderFilter | None, by: str | None, reason: str | None) -> None: ...


@dataclass
class MemoryReaderFilterStore:
    """In-memory store (tests, local development)."""

    changes: list[Change] = field(default_factory=list)
    role: str = ROLE

    def current(self) -> ReaderFilter | None:
        return self.changes[-1].value if self.changes else None

    def history(self, limit: int = 20) -> list[Change]:
        return list(reversed(self.changes))[:limit]

    def save(self, value: ReaderFilter | None, by: str | None, reason: str | None) -> None:
        self.changes.append(Change(value, datetime.now(UTC), by, reason))


class _Postgres:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._conn: Any = None
        self._lock = threading.Lock()

    def _run(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        import psycopg2  # noqa: PLC0415 - only needed with the database store

        with self._lock:
            for attempt in (1, 2):
                try:
                    if self._conn is None or self._conn.closed:
                        self._conn = psycopg2.connect(self._dsn, connect_timeout=5)
                        self._conn.autocommit = True
                    with self._conn.cursor() as cur:
                        cur.execute(sql, params)
                        return list(cur.fetchall()) if cur.description else []
                except psycopg2.OperationalError as err:
                    self._conn = None
                    if attempt == 2:
                        raise ReaderFilterStoreError("Reader filter store unavailable") from err
                except psycopg2.Error as err:
                    raise ReaderFilterStoreError("Reader filter store error") from err
        return []  # pragma: no cover - loop always returns or raises


def _value(raw: Any) -> ReaderFilter | None:
    return None if raw is None else ReaderFilter.from_json(raw)


class PostgresReaderFilterStore(_Postgres):
    """The admin GUI's view of ``access.role_grant_change`` for one role (SELECT, INSERT)."""

    def __init__(self, dsn: str, role: str = ROLE) -> None:
        super().__init__(dsn)
        self.role = role

    def current(self) -> ReaderFilter | None:
        rows = self._run(
            "SELECT value FROM access.role_grant_change WHERE role = %s ORDER BY id DESC LIMIT 1",
            (self.role,),
        )
        return _value(rows[0][0]) if rows else None

    def history(self, limit: int = 20) -> list[Change]:
        rows = self._run(
            "SELECT value, changed_at, changed_by, reason FROM access.role_grant_change "
            "WHERE role = %s ORDER BY id DESC LIMIT %s",
            (self.role, limit),
        )
        return [Change(_value(r[0]), r[1], r[2], r[3]) for r in rows]

    def save(self, value: ReaderFilter | None, by: str | None, reason: str | None) -> None:
        self._run(
            "INSERT INTO access.role_grant_change (role, value, changed_by, reason) "
            "VALUES (%s, %s::jsonb, %s, %s)",
            (self.role, None if value is None else json.dumps(value.to_json()), by, reason),
        )


type Grants = dict[str, ReaderFilter]


class PostgresReaderFilterSource(_Postgres):
    """The MCP server's only access: the setting in force per role (EXECUTE on one
    function). Roles without a setting, or set back to the defaults, are left out."""

    def __call__(self) -> Grants:
        out: Grants = {}
        for role, raw in self._run("SELECT role, value FROM access.role_grants()"):
            try:
                value = _value(raw)
            except ReaderFilterError:
                logger.warning("Invalid stored setting of role %s ignored", role)
                continue
            if value is not None:
                out[str(role)] = value
        return out


class CachedReaderFilter:
    """The settings in force per role, read from the store at most every ``ttl`` seconds.

    When the store is down, the last value read stays in force. Before the first
    successful read :meth:`current` returns None, and callers fail closed: an admin may
    have hidden more than the policy's defaults (ADR 097)."""

    def __init__(self, source: Any = None, *, ttl: float = 30.0) -> None:
        self._source = source
        self._ttl = ttl
        self._lock = threading.Lock()
        self._cached: Grants | None = None
        self._read_at: float | None = None

    def current(self) -> Grants | None:
        if self._source is None:
            return {}
        with self._lock:
            now = time.monotonic()
            if self._read_at is None or now - self._read_at >= self._ttl:
                try:
                    self._cached = dict(self._source())
                    self._read_at = now
                except Exception:  # keep the last known value when the store is down
                    logger.warning("Role settings store unavailable", exc_info=True)
                    if self._cached is not None:
                        self._read_at = now  # retry after ttl; until loaded, every call
            return self._cached
