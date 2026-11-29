"""The Home Assistant instance the data belongs to (ADR 096).

The states, statistics and registries in the lake are keyed by ``entity_id`` and time
only: two Home Assistant instances with a ``sensor.temperature`` would mix in one lake.
So the data are bound to one instance, and every connection (a new token or URL in the
admin GUI, a changed ``XOMTRA_HA_URL``, an add-on restored into another Home Assistant)
is checked against it before anything is written.

Home Assistant gives API clients no instance id (``core.uuid`` is readable only by
integrations, by zeroconf in the same network segment, and in backups for
administrators). xomtra therefore gives the data a UUID of its own
(``setup.ha_instance.id``) and recognises the instance by a *fingerprint*: salted
SHA-256 digests of the ids of its device and entity registry entries. Home Assistant
generates these ids at random (uuid4) when an entry is created and keeps them across
restarts, upgrades and backup restores, so another instance never has any of them,
while the same instance keeps most of them. Two fingerprints belong to the same
instance when they share at least one digest. The stored fingerprint is a stable sample
(the smallest :data:`SAMPLE_SIZE` digests) refreshed on every successful check, so it
follows entities that come and go.

An installation from before ADR 096 has data but no bound instance: the fingerprint of
the data is then taken from the lake itself (``bronze.ha_registry`` keeps the registry
ids), so even its first connection is checked.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from hacore import timezone

if TYPE_CHECKING:
    import duckdb

    from hacore.client import HAClient

logger = logging.getLogger(__name__)

SAMPLE_SIZE = 256
_SALT = b"xomtra-ha-instance:v1:"
# Registries whose item ids Home Assistant generates at random (bronze.REGISTRY_KEYS).
FINGERPRINT_REGISTRIES = ("devices", "entities")

Origin = Literal["connect", "migration", "lake"]
Status = Literal["bound", "same", "other", "resetting", "unchecked"]


class InstanceStoreError(Exception):
    """The instance binding cannot be read or written."""


class InstanceMismatchError(RuntimeError):
    """Home Assistant at the connection is another instance than the data's."""


class DataResetError(RuntimeError):
    """The data are being reset (ADR 096); nothing may write to the lake now."""


def digest(raw_id: str) -> str:
    return hashlib.sha256(_SALT + raw_id.encode()).hexdigest()[:16]


def fingerprint(ids: Iterable[str]) -> frozenset[str]:
    return frozenset(digest(i) for i in ids if i)


def sample(fp: Iterable[str], size: int = SAMPLE_SIZE) -> list[str]:
    """A stable subset: the same instance keeps choosing (mostly) the same digests."""
    return sorted(fp)[:size]


def same_instance(stored: Sequence[str], current: frozenset[str]) -> bool:
    """True if the stored fingerprint and the current one share a digest.

    An empty stored fingerprint (an instance without devices and entities) cannot be
    told apart and counts as the same.
    """
    return not stored or any(d in current for d in stored)


@dataclass(frozen=True, slots=True)
class Identity:
    fingerprint: frozenset[str]
    location_name: str | None = None
    ha_version: str | None = None
    time_zone: str | None = None  # IANA name from /api/config, validated (ADR 108)

    @property
    def sample(self) -> list[str]:
        return sample(self.fingerprint)


async def fetch_identity(ha: HAClient) -> Identity:
    """Fingerprint, name and version of the connected instance (a non-admin token)."""
    config, devices, entities = await asyncio.gather(
        ha.get_config(),
        ha.send_command("config/device_registry/list"),
        ha.send_command("config/entity_registry/list"),
    )
    ids = [str(item.get("id") or "") for item in [*(devices or []), *(entities or [])]]
    return Identity(
        fingerprint(ids),
        str((config or {}).get("location_name") or "") or None,
        str((config or {}).get("version") or ha.ha_version or "") or None,
        timezone.valid((config or {}).get("time_zone")),
    )


def lake_fingerprint(con: duckdb.DuckDBPyConnection, alias: str = "lake") -> frozenset[str]:
    """Fingerprint of the instance whose registries are in the lake (empty: none)."""
    from hacore import bronze  # noqa: PLC0415 - DuckDB only where a lake is used

    exists = con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE database_name = ? AND schema_name = ? "
        "AND table_name = ?",
        [alias, bronze.SCHEMA, bronze.REGISTRY],
    ).fetchone()
    if not exists or not exists[0]:
        return frozenset()
    rows = con.execute(
        f"SELECT DISTINCT item_id FROM {bronze.table(bronze.REGISTRY, alias)} "  # noqa: S608 - ours
        "WHERE registry IN (?, ?)",
        list(FINGERPRINT_REGISTRIES),
    ).fetchall()
    return fingerprint(str(r[0]) for r in rows)


# ---- store ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Binding:
    """The bound instance (``id`` None: none yet) and the state around it."""

    id: str | None
    fingerprint: tuple[str, ...] = ()
    location_name: str | None = None
    bound_at: datetime | None = None
    checked_at: datetime | None = None
    resetting: bool = False
    conflict_at: datetime | None = None


class InstanceStore(Protocol):
    def state(self) -> Binding: ...
    def bind(self, identity: Identity, url: str | None, origin: Origin, by: str) -> str | None: ...
    def checked(self, instance_id: str, identity: Identity) -> bool: ...
    def conflict(self, instance_id: str, identity: Identity, url: str | None, by: str) -> None: ...
    def time_zone(self, instance_id: str, time_zone: str) -> None: ...


class PostgresInstanceStore:
    """Through the functions of the schema ``setup`` (ingest and admin roles)."""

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
            raise InstanceStoreError(f"Home Assistant instance binding unavailable: {err}") from err

    def state(self) -> Binding:
        row = self._call(
            "SELECT id::text, fingerprint, location_name, bound_at, checked_at, resetting, "
            "conflict_at FROM setup.ha_instance_state()"
        )
        if row is None:
            return Binding(None)
        return Binding(row[0], tuple(row[1] or ()), row[2], row[3], row[4], bool(row[5]), row[6])

    def bind(self, identity: Identity, url: str | None, origin: Origin, by: str) -> str | None:
        row = self._call(
            "SELECT setup.ha_instance_bind(%s, %s, %s, %s, %s, %s)::text",
            (identity.sample, identity.location_name, identity.ha_version, url, origin, by),
        )
        return row[0] if row else None

    def checked(self, instance_id: str, identity: Identity) -> bool:
        row = self._call(
            "SELECT setup.ha_instance_checked(%s::uuid, %s, %s, %s)",
            (instance_id, identity.sample, identity.location_name, identity.ha_version),
        )
        return bool(row and row[0])

    def conflict(self, instance_id: str, identity: Identity, url: str | None, by: str) -> None:
        self._call(
            "SELECT setup.ha_instance_conflict_seen(%s::uuid, %s, %s, %s, %s, %s)",
            (instance_id, url, identity.location_name, identity.ha_version, identity.sample, by),
        )

    def time_zone(self, instance_id: str, time_zone: str) -> None:
        self._call("SELECT setup.ha_instance_time_zone(%s::uuid, %s)", (instance_id, time_zone))


@dataclass
class MemoryInstanceStore:
    """In-memory store with the semantics of the SQL functions (tests)."""

    bound: dict[str, Any] | None = None
    resetting: bool = False
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    checks: int = 0
    _next: int = 0

    def state(self) -> Binding:
        b = self.bound
        if b is None:
            return Binding(None, resetting=self.resetting)
        conflict = next(
            (c["seen_at"] for c in reversed(self.conflicts) if c["id"] == b["id"]), None
        )
        return Binding(
            b["id"],
            tuple(b["fingerprint"]),
            b.get("location_name"),
            resetting=self.resetting,
            conflict_at=conflict if conflict and conflict > b.get("checked_at", 0) else None,
        )

    def bind(self, identity: Identity, url: str | None, origin: Origin, by: str) -> str | None:
        if self.resetting:
            return None
        if self.bound is None:
            self._next += 1
            self.bound = {
                "id": f"00000000-0000-4000-8000-{self._next:012d}",
                "fingerprint": identity.sample,
                "location_name": identity.location_name,
                "url": url,
                "origin": origin,
                "by": by,
                "checked_at": time.monotonic(),
            }
        return str(self.bound["id"])

    def checked(self, instance_id: str, identity: Identity) -> bool:
        if self.bound is None or self.bound["id"] != instance_id:
            return False
        self.checks += 1
        self.bound.update(
            fingerprint=identity.sample,
            location_name=identity.location_name or self.bound.get("location_name"),
            checked_at=time.monotonic(),
        )
        return True

    def conflict(self, instance_id: str, identity: Identity, url: str | None, by: str) -> None:
        self.conflicts.append(
            {
                "id": instance_id,
                "url": url,
                "location_name": identity.location_name,
                "fingerprint": identity.sample,
                "by": by,
                "seen_at": time.monotonic(),
            }
        )

    def time_zone(self, instance_id: str, time_zone: str) -> None:
        if self.bound is not None and self.bound["id"] == instance_id:
            self.bound["time_zone"] = time_zone


# ---- check ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Verdict:
    """``bound``: just bound to this instance; ``same``: the bound one; ``other``: another
    instance; ``resetting``: a reset runs; ``unchecked``: no store (development)."""

    status: Status
    instance_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("bound", "same", "unchecked")


def check(  # noqa: PLR0911 - one exit per case
    store: InstanceStore,
    identity: Identity,
    url: str | None,
    *,
    by: str,
    lake_fp: Callable[[], frozenset[str]] | None = None,
    record_conflict: bool = True,
) -> Verdict:
    """Compare a connected instance with the data's, bind it if the data have none.

    ``record_conflict``: False where the connection is only offered (the setup page
    stores nothing then), True where it is in use (the ingest).
    """
    current = store.state()
    if current.resetting:
        return Verdict("resetting", current.id)
    if current.id is None:
        old = lake_fp() if lake_fp is not None else frozenset()
        if old and not same_instance(sample(old), identity.fingerprint):
            # Data of another instance from before ADR 096: bind them to that one.
            inst = store.bind(Identity(old), None, "lake", by)
            if inst is None:
                return Verdict("resetting")
            if record_conflict:
                store.conflict(inst, identity, url, by)
            logger.error(
                "The data in the lake come from another Home Assistant instance than the "
                "one at %s; nothing is written (ADR 096, see the admin GUI)",
                url,
            )
            return Verdict("other", inst)
        inst = store.bind(identity, url, "migration" if old else "connect", by)
        if inst is None:
            return Verdict("resetting")
        logger.info("Data bound to Home Assistant instance %s (%s)", inst, identity.location_name)
        _time_zone(store, inst, identity)
        return Verdict("bound", inst)
    if same_instance(current.fingerprint, identity.fingerprint):
        store.checked(current.id, identity)
        _time_zone(store, current.id, identity)
        return Verdict("same", current.id)
    if record_conflict:
        store.conflict(current.id, identity, url, by)
    logger.error(
        "Home Assistant at %s (%s) is another instance than the one the data belong to "
        "(%s); nothing is written. Fix the connection, or reset the data in the admin GUI "
        "(ADR 096).",
        url,
        identity.location_name or "unnamed",
        current.location_name or current.id,
    )
    return Verdict("other", current.id)


def _time_zone(store: InstanceStore, instance_id: str, identity: Identity) -> None:
    """Home Assistant's time zone for the effective one (ADR 108); never fails a check."""
    if identity.time_zone is None:
        return
    try:
        store.time_zone(instance_id, identity.time_zone)
    except InstanceStoreError as err:
        logger.warning("Home Assistant's time zone not stored: %s", err)


class InstanceGate:
    """What a writer of the lake asks before it writes (stream, worker, Dagster jobs).

    :meth:`verify` runs after every connection to Home Assistant; :meth:`may_write`
    before every write (cached for ``ttl`` seconds): it turns False when the bound
    instance changes or a reset starts, and the writer then reconnects and verifies
    again. Without a store (development, tests) everything is allowed.
    """

    def __init__(
        self,
        store: InstanceStore | None,
        *,
        by: str,
        lake_fp: Callable[[], frozenset[str]] | None = None,
        ttl: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store, self._by, self._lake_fp = store, by, lake_fp
        self._ttl, self._clock = ttl, clock
        self._verified: str | None = None
        self._state: Binding | None = None
        self._at = float("-inf")
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._store is not None

    def verify(self, identity: Identity, url: str | None) -> Verdict:
        if self._store is None:
            return Verdict("unchecked")
        verdict = check(self._store, identity, url, by=self._by, lake_fp=self._lake_fp)
        with self._lock:
            self._verified = verdict.instance_id if verdict.ok else None
            self._at = float("-inf")
        return verdict

    def _current(self, store: InstanceStore) -> Binding:
        with self._lock:
            if self._state is not None and self._clock() - self._at < self._ttl:
                return self._state
        state = store.state()
        with self._lock:
            self._state, self._at = state, self._clock()
        return state

    def may_write(self) -> bool:
        if self._store is None:
            return True
        if self._verified is None:
            return False
        try:
            state = self._current(self._store)
        except InstanceStoreError as err:
            logger.warning("%s", err)
            return False
        return state.id == self._verified and not state.resetting

    def resetting(self) -> bool:
        """True while a reset runs (writers that do not talk to HA ask only this)."""
        if self._store is None:
            return False
        try:
            return self._current(self._store).resetting
        except InstanceStoreError as err:
            logger.warning("%s", err)
            return False


async def verify_connection(gate: InstanceGate, ha: HAClient, url: str) -> Verdict:
    """Fetch the identity of the connected instance and check it; raises if not ok."""
    if not gate.enabled:
        return Verdict("unchecked")
    identity = await fetch_identity(ha)
    verdict = await asyncio.to_thread(gate.verify, identity, url)
    if verdict.status == "resetting":
        raise DataResetError("The data are being reset in the admin GUI; waiting")
    if not verdict.ok:
        raise InstanceMismatchError(
            f"Home Assistant at {url} is another instance than the one the data belong to"
        )
    return verdict
