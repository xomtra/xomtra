"""Continuous ingest of ``state_changed`` events with catch-up after outages.

On every (re)connect the stream

1. subscribes to ``state_changed`` (events are buffered from now on),
2. fills the gap since the newest state it stored live from the history API (catch-up),
3. flushes the buffer to bronze every ``flush_interval`` seconds or ``max_buffer`` rows.

Catch-up and events overlap on purpose; the bronze writer skips keys that already exist,
so nothing is lost and nothing is duplicated.

A state is stored as ``ha_live`` only when everything before it is stored too, so the
newest ``ha_live`` state is where the next catch-up starts, also after a restart. States
received while a catch-up is unfinished are stored as ``ha_catchup`` if it breaks off:
they are kept, but the gap before them stays open. The newest state of any source would
not do: history arrives in batches of entities, and a backfill may cover only a part.

A catch-up older than the silver lookback (``restate_threshold``) is recorded in
``bronze.ingest_gaps``; a Dagster sensor then restates silver for that range (ADR 031).
The gap that can be closed is limited by the recorder retention of Home Assistant
(``purge_keep_days``, 10 days by default); data of longer outages is lost (xomtra takes
data only from the running instance).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from hacore import bronze
from hacore.client import HAClient
from hacore.data_account import (
    CHECK_SECONDS,
    DataAccountAdminError,
    data_connection,
)
from hacore.errors import HAAuthError, HAError
from hacore.exclusions import DEFAULT_LABELS, ExclusionLabels, fetch_no_ingest
from hacore.ha_instance import (
    DataResetError,
    InstanceGate,
    InstanceMismatchError,
    InstanceStoreError,
    verify_connection,
)
from hacore.history import StateRow, us_to_datetime
from hacore.ingest import backfill_history
from hacore.lake import LAKE_ALIAS

logger = logging.getLogger(__name__)

SOURCE_LIVE = "ha_live"
# Received live while the gap before it was not filled yet (see the module docstring).
SOURCE_CATCHUP = "ha_catchup"


@dataclass(frozen=True, slots=True)
class StreamSettings:
    flush_interval: float = 30.0
    max_buffer: int = 5_000
    ping_interval: float = 30.0
    max_catchup: timedelta = timedelta(days=10)
    catchup_overlap: timedelta = timedelta(minutes=5)
    # Silver recomputes the last 3 hours on every run; older catch-ups need a restate.
    restate_threshold: timedelta = timedelta(hours=2)
    reconnect_min: float = 2.0
    reconnect_max: float = 300.0
    heartbeat_file: Path | None = None
    # How often the no-ingest labels are re-read from the registries.
    exclusions_refresh: float = 300.0
    labels: ExclusionLabels = DEFAULT_LABELS
    # False while the lake's disk is too full: the stream writes nothing, disconnects
    # and waits; after that it catches up from Home Assistant's history.
    can_write: Callable[[], bool] | None = None
    paused_poll: float = 60.0
    # How often the data account is checked again (ADR 126 D; it must not be an admin).
    account_check: float = CHECK_SECONDS


class DiskLowError(RuntimeError):
    """The lake's disk is too full to write."""


class StateStream:
    def __init__(
        self,
        ha_url: str,
        ha_token: str,
        lake_factory: Callable[[], duckdb.DuckDBPyConnection],
        settings: StreamSettings | None = None,
        *,
        alias: str = LAKE_ALIAS,
        gate: InstanceGate | None = None,
        resolve: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        # gate: the data's Home Assistant instance (ADR 096), checked after every
        # connect and before every write. resolve: the current URL and token, read
        # again before every connect (a new token entered in the admin GUI).
        self._gate = gate
        self._resolve = resolve
        self._url = ha_url
        self._token = ha_token
        self._lake_factory = lake_factory
        self._settings = settings or StreamSettings()
        self._alias = alias
        self._buffer: list[StateRow] = []
        self._lake: duckdb.DuckDBPyConnection | None = None
        self._lake_lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._exclude: frozenset[str] = frozenset()
        # Whether this connection knows the no-ingest labels: nothing is stored before,
        # nor when reading them again failed.
        self._labels_read = False
        self._labels_at = 0.0  # time.monotonic of the last reading
        # Everything before the buffered events is stored: they may be stored as live.
        self._caught_up = False
        # Of an unfinished catch-up: where its gap starts. Read up to: this process need
        # not read it again. Both only save work; the lake alone decides after a restart.
        self._gap_start: datetime | None = None
        self._read_until: datetime | None = None
        self.written = 0

    # -- public ------------------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Run until ``stop()``; reconnects with exponential backoff and jitter."""
        delay = self._settings.reconnect_min
        while not self._stop.is_set():
            if not self._may_write():
                await self._wait_for_space()
                continue
            started = time.monotonic()
            try:
                await self.run_once()
            except DiskLowError:
                logger.warning("Stream paused: the lake's disk is too full")
                continue
            except (
                InstanceMismatchError,
                DataResetError,
                InstanceStoreError,
                DataAccountAdminError,
            ) as err:
                # Nothing is written until the connection is fixed or the data reset.
                logger.warning("Stream paused: %s", err)
                self._drop_buffer()
                self._gap_start = self._read_until = None  # the data may have been reset
                self._heartbeat()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=self._settings.paused_poll)
                continue
            except HAAuthError:
                # A wrong token does not heal by retrying quickly.
                logger.exception("Home Assistant rejected the token")
                delay = self._settings.reconnect_max
            except (HAError, OSError, TimeoutError, duckdb.Error) as err:
                logger.warning("Stream interrupted: %s", err)
            if self._stop.is_set():
                break
            if time.monotonic() - started > 60:
                delay = self._settings.reconnect_min
            sleep = delay * (0.5 + random.random())  # noqa: S311 - jitter, not crypto
            logger.info("Reconnecting in %.0f s", sleep)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=sleep)
            delay = min(delay * 2, self._settings.reconnect_max)
        with contextlib.suppress(DiskLowError, DataResetError, InstanceStoreError):
            await self._flush()
        self._close_lake()

    def _may_write(self) -> bool:
        check = self._settings.can_write
        return check is None or check()

    async def _wait_for_space(self) -> None:
        """Wait while the disk is too full (logged once per pause)."""
        logger.warning("Stream paused until the lake's disk has space again")
        while not self._stop.is_set() and not self._may_write():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._settings.paused_poll)
        if not self._stop.is_set():
            logger.info("Disk space is back; the stream resumes and catches up")

    async def run_once(self) -> None:
        """One connection lifetime: subscribe, catch up, flush until disconnect/stop."""
        self._caught_up = self._labels_read = False
        if self._resolve is not None:
            self._url, self._token = await asyncio.to_thread(self._resolve)
        async with data_connection(
            self._url, self._token, check_every=self._settings.account_check
        ) as ha:
            if self._gate is not None:
                await verify_connection(self._gate, ha, self._url)
            unsubscribe = await ha.subscribe_events(self._on_event, "state_changed")
            try:
                await self._refresh_exclusions(ha)
                await self._catch_up(ha)
                await self._pump(ha)
            except DataAccountAdminError:
                # Nothing more of a refused account is stored; what it received since the
                # last flush comes from the history once the account is a plain one.
                self._drop_buffer()
                raise
            finally:
                with contextlib.suppress(HAError, OSError, TimeoutError):
                    await unsubscribe()
                await self._flush()

    # -- internals ---------------------------------------------------------------

    def _on_event(self, event: dict[str, Any]) -> None:
        new_state = (event.get("data") or {}).get("new_state")
        if not new_state:  # entity removed
            return
        if new_state.get("entity_id") in self._exclude:
            return
        try:
            self._buffer.append(StateRow.from_state_object(new_state))
        except (KeyError, ValueError, TypeError):
            logger.warning("Ignoring malformed state_changed event")

    def _labels_due(self) -> bool:
        return time.monotonic() - self._labels_at >= self._settings.exclusions_refresh

    async def _refresh_exclusions(self, ha: HAClient) -> None:
        self._labels_read = False
        exclude = await fetch_no_ingest(ha, self._settings.labels)
        if exclude != self._exclude:
            logger.info("Entities labelled %s: %d", self._settings.labels.no_ingest, len(exclude))
        self._exclude = exclude
        self._labels_read = True
        self._labels_at = time.monotonic()
        # Drop buffered states of entities that were just labelled.
        self._buffer = [r for r in self._buffer if r.entity_id not in exclude]

    def _connection(self) -> duckdb.DuckDBPyConnection:
        if self._lake is None:
            self._lake = self._lake_factory()
            bronze.ensure_schema(self._lake, self._alias)
        return self._lake

    def _close_lake(self) -> None:
        if self._lake is not None:
            self._lake.close()
            self._lake = None

    async def _catch_up(self, ha: HAClient) -> None:
        now = datetime.now(UTC)
        oldest = now - self._settings.max_catchup
        async with self._lake_lock:
            newest, live = await asyncio.to_thread(self._stored_until, oldest)
        if newest is None:
            logger.info("No stored states yet: no catch-up (run the history backfill)")
            self._gap_start = self._read_until = None
            self._caught_up = True
            return
        known = [t for t in (live, self._read_until) if t is not None]
        start = max(known) - self._settings.catchup_overlap if known else oldest
        if start <= oldest:
            logger.warning(
                "No state stored live since %s; catching up only %s. A gap before that stays.",
                oldest.isoformat(),
                self._settings.max_catchup,
            )
            start = oldest
        # A resumed catch-up belongs to the gap found first: silver needs all of it.
        gap_start = self._gap_start = min(start, self._gap_start or start)
        result = await backfill_history(
            ha,
            self._connection(),
            start,
            now,
            exclude=self._exclude,
            alias=self._alias,
            on_window=functools.partial(self._window_read, ha),
        )
        written = result.written.get("states", 0)
        self.written += written
        logger.info("Catch-up from %s: %d states written", start.isoformat(), written)
        # An earlier attempt, also one before a restart, may have written the rows.
        filled = written > 0 or newest > (live or oldest)
        if filled and now - gap_start > self._settings.restate_threshold:
            async with self._lake_lock:
                await asyncio.to_thread(
                    bronze.record_gap,
                    self._connection(),
                    gap_start,
                    now,
                    written,
                    alias=self._alias,
                )
            logger.info("Gap recorded; silver will be restated from %s", gap_start.isoformat())
        self._gap_start = None
        self._caught_up = True
        # The first live state marks the gap as filled for the next start.
        await self._flush()

    def _stored_until(self, oldest: datetime) -> tuple[datetime | None, datetime | None]:
        """The newest stored state, and the newest one stored live since ``oldest``."""
        con = self._connection()
        newest = bronze.state_watermark_us(con, self._alias)
        if newest is None:
            return None, None
        live = bronze.state_watermark_us(con, self._alias, source=SOURCE_LIVE, since=oldest)
        return us_to_datetime(newest), None if live is None else us_to_datetime(live)

    async def _window_read(self, ha: HAClient, until: datetime) -> frozenset[str]:
        """After every window of the catch-up: what is stored, and the current labels."""
        self._read_until = until
        if self._labels_due():
            await self._refresh_exclusions(ha)
        return self._exclude

    async def _pump(self, ha: HAClient) -> None:
        s = self._settings
        last_flush = last_ping = time.monotonic()
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=1.0)
            if not ha.connected:
                raise HAError("Connection to Home Assistant lost")
            await ha.check()  # the data account, once an hour (ADR 126 D)
            now = time.monotonic()
            if now - last_ping >= s.ping_interval:
                await ha.ping()
                last_ping = now
            if self._labels_due():
                await self._refresh_exclusions(ha)
            if len(self._buffer) >= s.max_buffer or now - last_flush >= s.flush_interval:
                await self._flush()
                last_flush = now
                self._heartbeat()

    def _drop_buffer(self) -> None:
        """Forget the buffered states. The next catch-up reads them again, so what arrives
        until then has a gap before it."""
        self._buffer.clear()
        self._caught_up = False

    async def _flush(self) -> None:
        if not self._buffer:
            return
        if not self._labels_read:
            # The labels are unknown or may have changed since the last connection. Dropped:
            # the next catch-up reads the states of the entities that may be stored.
            self._buffer.clear()
            return
        if not self._may_write():
            # Dropped: the catch-up after the pause reads them from Home Assistant.
            self._drop_buffer()
            raise DiskLowError("the lake's disk is too full")
        if self._gate is not None and not await asyncio.to_thread(self._gate.may_write):
            # The data's instance changed or a reset started (ADR 096): reconnect and
            # verify again; the catch-up re-reads what was buffered.
            self._drop_buffer()
            raise DataResetError("the Home Assistant instance of the data changed")
        rows, self._buffer = self._buffer, []
        source = SOURCE_LIVE if self._caught_up else SOURCE_CATCHUP
        async with self._lake_lock:
            try:
                written = await asyncio.to_thread(
                    lambda: bronze.write_states(
                        self._connection(), rows, source=source, alias=self._alias
                    )
                )
            except BaseException:
                # Keep the rows for the next attempt; a reconnect also re-reads history.
                self._buffer[:0] = rows
                self._close_lake()
                raise
        self.written += written
        logger.debug("Flushed %d states (%d new)", len(rows), written)

    def _heartbeat(self) -> None:
        path = self._settings.heartbeat_file
        if path is not None:
            with contextlib.suppress(OSError):
                path.touch()
