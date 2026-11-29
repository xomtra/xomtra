"""The effective time zone of an installation (ADR 108); the lake stays in UTC.

It decides the schedules, the day buckets and weeks of the MCP tools and the hour and
weekday in the analyses. The first valid source wins: ``admin`` (chosen in the admin
GUI), ``env`` (``XOMTRA_TIMEZONE``), ``upgrade`` (the pin that keeps an older compose
installation on UTC), ``ha`` (the bound Home Assistant instance, ``/api/config``,
ADR 096), ``os`` (``TZ`` or ``/etc/localtime``, not the image's UTC; the add-on gets
``TZ`` from the Supervisor), ``fallback`` (UTC, with a warning).

A value that is not an IANA name is skipped with a warning; values from Home Assistant,
the environment and the admin GUI are untrusted. Every service reads the stored values
through ``setup.time_zone()`` (the MCP server may call nothing else).
"""

from __future__ import annotations

import logging
import os
import threading
import time
import zoneinfo
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

Source = Literal["admin", "env", "upgrade", "ha", "os", "fallback"]
FALLBACK = "UTC"
MAX_LENGTH = 64
CACHE_SECONDS = 600.0
# Before the first successful read of the database, ask it again this soon.
RETRY_SECONDS = 30.0
# What a container image says without anyone choosing: not a choice of the user.
_IMAGE_DEFAULTS = frozenset({"UTC", "Etc/UTC", "Etc/UCT", "UCT", "Universal", "Zulu"})
# Files of the zoneinfo tree that are no zone name (the local time, rules, other trees).
_NOT_ZONES = frozenset({"localtime", "posixrules", "Factory"})


def valid(name: object) -> str | None:
    """The IANA name if ``name`` is one, else None (never raises)."""
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not name or len(name) > MAX_LENGTH or name.startswith(("/", ".")) or ".." in name:
        return None
    if name in _NOT_ZONES or name.startswith(("posix/", "right/")):
        return None
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    return name


def canonical_zones() -> frozenset[str]:
    """The zones (not the links) of the IANA data, from ``tzdata.zi``.

    Old link names such as US/Eastern or Europe/Kiev are left out: newer Debian and
    Ubuntu move them to tzdata-legacy, so Postgres may not know them. Empty if no
    ``tzdata.zi`` is found.
    """
    dirs: list[Path] = []
    try:
        import tzdata  # type: ignore[import-untyped]  # noqa: PLC0415 - optional package

        dirs.append(Path(tzdata.__file__).parent / "zoneinfo")
    except ImportError:
        pass
    dirs += [Path(p) for p in zoneinfo.TZPATH]
    for base in dirs:
        try:
            lines = (base / "tzdata.zi").read_text(encoding="ascii").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        return frozenset(
            name
            for line in lines
            if line.startswith("Z ") and (name := line.split()[1]) and valid(name) == name
        )
    return frozenset()


def os_time_zone(
    environ: dict[str, str] | None = None, localtime: Path = Path("/etc/localtime")
) -> str | None:
    """``TZ`` or the zone ``/etc/localtime`` links to; None for the UTC of an image."""
    env = os.environ if environ is None else environ
    name = (env.get("TZ") or "").lstrip(":").strip()
    if not name:
        try:
            target = str(localtime.resolve(strict=True))
        except OSError:
            return None
        marker = "/zoneinfo/"
        name = target.split(marker, 1)[1] if marker in target else ""
        name = name.removeprefix("posix/").removeprefix("right/")  # same zone, other tree
    return None if name in _IMAGE_DEFAULTS else (name or None)


@dataclass(frozen=True, slots=True)
class Effective:
    name: str
    source: Source
    skipped: tuple[str, ...] = ()  # warnings: sources passed over for an invalid name

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.name)


def resolve(
    *, admin: str | None, env: str | None, ha: str | None, os_tz: str | None, pin: str | None = None
) -> Effective:
    skipped: list[str] = []
    candidates: tuple[tuple[Source, str | None], ...] = (
        ("admin", admin),
        ("env", env),
        ("upgrade", pin),
        ("ha", ha),
        ("os", os_tz),
    )
    for source, value in candidates:
        if not value or not value.strip():
            continue
        name = valid(value)
        if name is None:
            skipped.append(f"{source}: {value.strip()[:MAX_LENGTH]!r} is not an IANA time zone")
            continue
        return Effective(name, source, tuple(skipped))
    return Effective(FALLBACK, "fallback", tuple(skipped))


# ---- store ----------------------------------------------------------------------------


class StoreError(Exception):
    """The stored time zone cannot be read or written."""


@dataclass(frozen=True, slots=True)
class Stored:
    setting: str | None = None  # chosen in the admin GUI (or the upgrade pin)
    setting_source: str | None = None  # admin | upgrade
    ha: str | None = None  # of the bound Home Assistant instance


class TimeZoneStore(Protocol):
    def read(self) -> Stored: ...


class PostgresTimeZoneStore:
    """``setup.time_zone()`` for every role; recording the effective time zone for the ingest."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def _call(self, sql: str, args: tuple[Any, ...] = ()) -> tuple[Any, ...] | None:
        import psycopg2  # noqa: PLC0415 - only needed with a database

        try:
            with (
                closing(psycopg2.connect(self._dsn, connect_timeout=5)) as conn,
                conn,
                conn.cursor() as cur,
            ):
                cur.execute(sql, args)
                return cur.fetchone() if cur.description else None
        except psycopg2.Error as err:
            raise StoreError(f"Stored time zone unavailable: {err}") from err

    def read(self) -> Stored:
        row = self._call("SELECT setting, setting_source, ha FROM setup.time_zone()")
        return Stored(*row) if row else Stored()

    def record(self, effective: Effective, by: str) -> None:
        """Log the effective time zone if it changed since the last record."""
        self._call(
            "SELECT setup.time_zone_effective(%s, %s, %s)", (effective.name, effective.source, by)
        )

    def choose(self, name: str | None, *, by: str) -> bool:
        """The admin GUI's choice (ADR 108 part 2); None removes it. True if recorded."""
        if name is not None:
            checked = valid(name)
            if checked is None:
                raise ValueError("not an IANA time zone name")
            name = checked
        try:
            row = self._call("SELECT setup.time_zone_choose(%s, %s)", (name, by))
        except StoreError as err:
            if "not a time zone name" in str(err):  # Postgres' zone files lack it
                raise ValueError("a time zone name the database does not know") from err
            raise
        return bool(row and row[0])

    def upgrade(self, *, keep_utc: bool, by: str) -> bool:
        """Once after the upgrade to ADR 108: pin UTC if ``keep_utc``; True if pinned."""
        row = self._call("SELECT setup.time_zone_upgrade(%s, %s)", (keep_utc, by))
        return bool(row and row[0])


@dataclass
class MemoryTimeZoneStore:
    stored: Stored = Stored()
    fail: bool = False

    def read(self) -> Stored:
        if self.fail:
            raise StoreError("Stored time zone unavailable: test")
        return self.stored


class Resolver:
    """The effective time zone, read at most every ``ttl`` seconds (no restart needed).

    Without a store only the environment and the OS count. When the store cannot be
    read, the last values read stay in use; before the first successful read it is asked
    again after :data:`RETRY_SECONDS`. A change that ``on_change`` could not record is
    recorded again at the next read.
    """

    def __init__(
        self,
        env: str | None,
        store: TimeZoneStore | None = None,
        *,
        ttl: float = CACHE_SECONDS,
        os_tz: Callable[[], str | None] = os_time_zone,
        on_change: Callable[[Effective], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._env, self._store, self._ttl = env, store, ttl
        self._os_tz, self._on_change, self._clock = os_tz, on_change, clock
        self._stored = Stored()
        self._read_once = store is None
        self._current: Effective | None = None
        self._unrecorded = False
        self._at = float("-inf")
        self._lock = threading.Lock()

    def invalidate(self) -> None:
        with self._lock:
            self._at = float("-inf")

    def due(self) -> bool:
        """True if the next :meth:`get` reads the store."""
        with self._lock:
            return self._due()

    def _due(self) -> bool:
        ttl = self._ttl if self._read_once else min(self._ttl, RETRY_SECONDS)
        return self._current is None or self._clock() - self._at >= ttl

    def get(self) -> Effective:
        with self._lock:
            if self._current is not None and not self._due():
                return self._current
        # The database is read outside the lock (up to the connect timeout).
        stored: Stored | None = None
        if self._store is not None:
            try:
                stored = self._store.read()
            except StoreError as err:
                logger.warning("%s; the last known values stay in use", err)
        with self._lock:
            if stored is not None:
                self._stored, self._read_once = stored, True
            pinned = self._stored.setting_source == "upgrade"
            found = resolve(
                admin=None if pinned else self._stored.setting,
                env=self._env,
                pin=self._stored.setting if pinned else None,
                ha=self._stored.ha,
                os_tz=self._os_tz(),
            )
            changed = self._current != found
            record = changed or self._unrecorded
            self._current, self._at = found, self._clock()
        if changed:
            for warning in found.skipped:
                logger.warning("Time zone source skipped: %s", warning)
            if found.source == "fallback":
                logger.warning(
                    "No time zone set or known from Home Assistant: UTC is used (set "
                    "XOMTRA_TIMEZONE or the time zone of Home Assistant)"
                )
            logger.info("Effective time zone: %s (source: %s)", found.name, found.source)
        if record and self._on_change is not None:
            try:
                self._on_change(found)
                self._unrecorded = False
            except StoreError as err:
                self._unrecorded = True
                logger.warning("%s; recorded again at the next read", err)
        return found

    @property
    def name(self) -> str:
        return self.get().name

    @property
    def zone(self) -> ZoneInfo:
        return self.get().zone


_shared: dict[tuple[str | None, str | None, str | None], Resolver] = {}
_shared_lock = threading.Lock()


def shared(
    env: str | None,
    dsn: str | None,
    *,
    recorder: str | None = None,
    on_create: Callable[[PostgresTimeZoneStore], None] | None = None,
) -> Resolver:
    """One resolver per process for an ``XOMTRA_TIMEZONE``, a database and a recorder.

    ``recorder``: the name under which changes of the effective time zone are logged
    (the ingest only; the MCP and admin roles may not). ``on_create`` runs once with the
    store, when the resolver is created.
    """
    key = (env, dsn, recorder)
    with _shared_lock:
        found = _shared.get(key)
        if found is None:
            store = PostgresTimeZoneStore(dsn) if dsn else None
            if store is not None and on_create is not None:
                on_create(store)
            on_change = None
            if store is not None and recorder is not None:
                by = recorder

                def on_change(e: Effective, store: PostgresTimeZoneStore = store) -> None:
                    store.record(e, by)

            found = Resolver(env, store, on_change=on_change)
            _shared[key] = found
    return found
