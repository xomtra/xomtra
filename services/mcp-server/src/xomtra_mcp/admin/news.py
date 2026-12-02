"""The news job of the admin GUI (ADR 075 §6, §8 to §10).

Once a day, at a random time drawn anew each UTC day, the admin downloads the signed
news file (``hacore.news.attempt``); only the admin does, never the MCP server or the
ingest. ``XOMTRA_NEWS=false`` turns the channel off and ``XOMTRA_NEWS_COUNT=false`` only
the count mark; ``false`` in the configuration cannot be overridden in the admin GUI.
The switches of the admin GUI (``news.setting``) can only turn more off: the job reads
them before every attempt, so effective is "configuration AND admin" (§10), and with
the switches unreadable nothing is attempted.

Every attempt goes to the audit before it starts and again with its result, which names
a rule and never content; with the audit down nothing is attempted.
Nothing leaves the job: an error is logged and the job carries on (ADR 075 §9).
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from hacore import news
from hacore.news import schedule
from hacore.news.store import PostgresNewsStore, Switches

logger = logging.getLogger(__name__)

# The longest single sleep: a changed wall clock (suspend, NTP) is noticed within it.
MAX_SLEEP = timedelta(hours=1)
# After an error outside an attempt (a bug, the database gone): wait, then go on.
ERROR_PAUSE = timedelta(minutes=15)
EDITIONS = {"lite": "addon", "full": "compose"}
DONE_TODAY = "already checked today"

Audit = Callable[[str, dict[str, Any]], Awaitable[None]]


def news_edition(xomtra_edition: str) -> str:
    """The edition in the User-Agent: ``addon`` (lite, ADR 050) or ``compose``."""
    return EDITIONS.get(xomtra_edition.strip().lower(), "compose")


def connector(dsn: str) -> Callable[[], Any]:
    def connect() -> Any:
        import psycopg2  # noqa: PLC0415 - only needed with the database

        return psycopg2.connect(dsn, connect_timeout=5)

    return connect


class NewsJob:
    """The scheduler of the news channel; one per admin process."""

    def __init__(
        self,
        store: news.NewsStore,
        audit: Audit,
        *,
        version: str,
        edition: str,
        count_enabled: bool,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        rng: random.Random | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        switches: Callable[[], Switches],
    ) -> None:
        self.store = store
        self.switches = switches  # required: no source means no job (fail-closed)
        self.audit = audit
        self.version = version
        self.edition = edition
        self.count_enabled = count_enabled
        self.clock = clock
        self.rng = rng or random.SystemRandom()
        self.sleep = sleep
        self._lock = asyncio.Lock()  # one attempt at a time in this process

    async def run(self) -> None:
        """Runs until cancelled."""
        state: schedule.State | None = None
        recorded: tuple[bool, bool] | None = None
        while True:
            try:
                admin = await asyncio.to_thread(self.switches)
                config = (admin.news, self.count_enabled and admin.news_count)
                if config != recorded:  # the configuration first, so the audit shows why
                    await self.audit(
                        "news_config",
                        {"news": config[0], "news_count": config[1], "edition": self.edition},
                    )
                    recorded = config
                if not admin.news:  # off in the admin GUI: look again within MAX_SLEEP
                    await self.sleep(MAX_SLEEP.total_seconds())
                    continue
                if state is None:
                    state = await self._load()
                state, at = schedule.next_attempt(state, self.clock(), self.rng)
                wait = at - self.clock()
                if wait > timedelta(0):
                    await self.sleep(min(wait, MAX_SLEEP).total_seconds())
                    continue
                state, _ = await self.check(state, count_enabled=config[1])
                if schedule.next_attempt(state, self.clock(), self.rng)[1] <= self.clock():
                    # No progress (the news store failed inside the attempt): never a
                    # tight loop, pause and load the stored state again (#162 review N1).
                    logger.warning("news: attempt made no progress; next try in %s", ERROR_PAUSE)
                    state = None
                    await self.sleep(ERROR_PAUSE.total_seconds())
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("news: job error; next try in %s", ERROR_PAUSE)
                state = None  # load the stored state again
                await self.sleep(ERROR_PAUSE.total_seconds())

    async def _load(self) -> schedule.State:
        initial = schedule.first_state(self.clock(), self.rng)
        state, _ = await asyncio.to_thread(self.store.load, initial)
        return state

    async def check_now(self) -> str:
        """An admin's "check now": today's next attempt, brought forward. Same rules as
        a scheduled one (switches, audit, count mark at most once a day); nothing more
        once today's attempts are over. The state loaded here is only the first-start
        value: check() and attempt() read the stored state again under the lock."""
        _, result = await self.check(await self._load())
        return result

    async def check(
        self,
        state: schedule.State,
        *,
        count_enabled: bool | None = None,
    ) -> tuple[schedule.State, str]:
        """One attempt and its audit record; the count mark only if both allow it.

        ``state`` is the caller's copy; attempt() loads the stored state itself (and
        uses ``state`` only when nothing is stored yet), all under this lock, so a
        stale copy cannot undo a stored attempt."""
        async with self._lock:
            # Every attempt reads the admin switches itself, whoever calls it (the run
            # loop or a later "check now"); unreadable means an error and no attempt.
            admin = await asyncio.to_thread(self.switches)
            if not admin.news:
                return state, "off in the admin GUI"
            # The stored state decides, not the caller's copy: once today's attempts are
            # over (a success, or the last retry) no caller adds another one, so an
            # admin's "check now" stays within the 1 to 4 requests a day (ADR 075 §9).
            # Unreadable: no attempt (fail-closed), the caller tries again later.
            try:
                stored = await self._load()
            except Exception:
                logger.warning("news: state not readable, nothing attempted")
                result = "store unavailable"
                await self.audit("news_check", {"result": result, "edition": self.edition})
                return state, result
            if stored.done_day == self.clock().astimezone(UTC).date():
                return stored, DONE_TODAY
            count = (
                self.count_enabled
                and admin.news_count
                and (True if count_enabled is None else count_enabled)
            )
            # Recorded before anything can leave: with the audit down there is no attempt
            # (the error reaches run(), which pauses) (#162 negative tests N2).
            await self.audit("news_attempt", {"edition": self.edition, "count_enabled": count})
            now = self.clock()
            new, result = await asyncio.to_thread(
                news.attempt,
                self.store,
                state,
                now,
                version=self.version,
                edition=self.edition,
                count_enabled=count,
                checked=stored,  # the claim fails if the state changed since this gate
            )
            await self.audit("news_check", {"result": result[:80], "edition": self.edition})
            logger.info("news: %s", result)
            return new, result


def build_job(
    dsn: str | None,
    audit: Audit,
    *,
    enabled: bool,
    count_enabled: bool,
    version: str,
    xomtra_edition: str,
) -> NewsJob | None:
    """The job, or None when the channel is off in the configuration or has no database."""
    if not enabled:
        logger.info("news: off (XOMTRA_NEWS=false)")
        return None
    if not dsn:
        logger.info("news: off (no audit database)")
        return None
    store = PostgresNewsStore(connector(dsn))
    return NewsJob(
        store,
        audit,
        version=version,
        edition=news_edition(xomtra_edition),
        count_enabled=count_enabled,
        switches=store.switches,
    )


def card_store(dsn: str) -> PostgresNewsStore:
    """The store the card News on the Overview reads (no attempt, no network)."""
    return PostgresNewsStore(connector(dsn))
