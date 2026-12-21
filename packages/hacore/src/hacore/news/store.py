"""State of the news channel in the audit database, schema ``news`` (migrations 0004, 0008, 0018).

Takes a ``connect`` callable (DB-API, the admin role) so that hacore needs no driver.
Accepting a file is one transaction: items, trust and the result of the attempt change
together or not at all. Attempts can overlap (the daily one and a manual check), so
``save_attempt`` locks the state row and checks the stored trust again before it keeps
a file: a key revoked in the meantime, or a file no longer newer, is refused.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from hacore.news.feed import Feed, Item, Trust
from hacore.news.schedule import State

Connect = Callable[[], Any]

_STATE_COLUMNS = "first_due, done_day, counted_day, failures, failure_day, retry_at"


class StaleAttemptError(RuntimeError):
    """Another attempt stored a newer trust since this one loaded it."""


@dataclass(frozen=True)
class Switches:
    """The switches of the admin GUI (ADR 075 §10); no stored row means news on and the
    count off: only the administrator's own choice turns the count on (ADR 134 point 7A)."""

    news: bool = True
    news_count: bool = False


@dataclass(frozen=True)
class Shown:
    """What the admin GUI shows: the switches, the last attempt, the last verified file
    and its items, read in one snapshot."""

    last_attempt_at: datetime | None = None
    last_result: str | None = None
    last_success_at: datetime | None = None
    expires: datetime | None = None
    latest: dict[str, str] = field(default_factory=dict)
    items: tuple[Item, ...] = ()
    switches: Switches = field(default_factory=Switches)


class PostgresNewsStore:
    def __init__(self, connect: Connect) -> None:
        self._connect = connect

    def load(self, initial: State) -> tuple[State, Trust]:
        """The stored schedule (``initial`` is stored on the first call) and trust."""
        with closing(self._connect()) as conn, conn, conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO news.feed_state (id, {_STATE_COLUMNS}) "  # noqa: S608 - constant
                "VALUES (1, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                _state_row(initial),
            )
            cur.execute(f"SELECT {_STATE_COLUMNS} FROM news.feed_state WHERE id = 1")  # noqa: S608
            row = cur.fetchone()
            cur.execute("SELECT key_name, max_seq, sha256 FROM news.key_state")
            keys = cur.fetchall()
            cur.execute("SELECT key_name FROM news.revoked_key")
            revoked = frozenset(r[0] for r in cur.fetchall())
        state = State(*row)
        trust = Trust(
            max_seq={k: int(s) for k, s, _ in keys},
            digest={k: d for k, _, d in keys},
            revoked=revoked,
        )
        return state, trust

    def save_attempt(
        self,
        state: State,
        now: datetime,
        result: str,
        feed: Feed | None = None,
        *,
        expected: State | None = None,
    ) -> None:
        """Store the schedule and the result; with ``feed`` also the accepted file.

        With ``expected`` (the claim before a download) only if the stored schedule is
        still the one this attempt loaded: else another process claimed or finished an
        attempt meanwhile and :class:`StaleAttemptError` is raised (#215 review N215-2).
        """
        with closing(self._connect()) as conn, conn, conn.cursor() as cur:
            # Serializes overlapping attempts; the checks below see what the other committed.
            cur.execute(
                f"SELECT {_STATE_COLUMNS} FROM news.feed_state WHERE id = 1 FOR UPDATE"  # noqa: S608
            )
            row = cur.fetchone()
            if expected is not None and (row is None or State(*row) != _persisted(expected)):
                raise StaleAttemptError("another attempt was stored meanwhile")
            if feed is not None:
                _check_still_trusted(cur, feed)
            cur.execute(
                "UPDATE news.feed_state SET first_due = %s, done_day = %s, counted_day = %s, "
                "failures = %s, failure_day = %s, retry_at = %s, last_attempt_at = %s, "
                "last_result = %s WHERE id = 1",
                (*_state_row(state), now, result[:80]),
            )
            if feed is None:
                return
            cur.execute(
                "UPDATE news.feed_state SET last_success_at = %s, key_name = %s, seq = %s, "
                "issued = %s, expires = %s, latest = %s WHERE id = 1",
                (now, feed.key_name, feed.seq, feed.issued, feed.expires, json.dumps(feed.latest)),
            )
            cur.execute(
                "INSERT INTO news.key_state (key_name, max_seq, sha256, updated_at) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (key_name) DO UPDATE SET "
                "max_seq = EXCLUDED.max_seq, sha256 = EXCLUDED.sha256, "
                "updated_at = EXCLUDED.updated_at",
                (feed.key_name, feed.seq, feed.sha256, now),
            )
            for key in sorted(feed.revoked_keys):
                cur.execute(
                    "INSERT INTO news.revoked_key (key_name, seq) VALUES (%s, %s) "
                    "ON CONFLICT (key_name) DO NOTHING",
                    (key, feed.seq),
                )
            cur.execute("DELETE FROM news.item")
            for item in feed.items:
                cur.execute(
                    "INSERT INTO news.item (id, severity, editions, versions, published, "
                    "expires, title, body_md) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        item.id,
                        item.severity,
                        list(item.editions),
                        item.versions,
                        item.published,
                        item.expires,
                        json.dumps(dict(item.title)),
                        json.dumps(dict(item.body_md)),
                    ),
                )

    def switches(self) -> Switches:
        with closing(self._connect()) as conn, conn, conn.cursor() as cur:
            cur.execute("SELECT news, news_count FROM news.setting WHERE id = 1")
            row = cur.fetchone()
        return Switches(bool(row[0]), bool(row[1])) if row else Switches()

    def set_switches(self, switches: Switches, by_whom: str) -> None:
        with closing(self._connect()) as conn, conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO news.setting (id, news, news_count, changed_at, changed_by) "
                "VALUES (1, %s, %s, now(), %s) ON CONFLICT (id) DO UPDATE SET "
                "news = EXCLUDED.news, news_count = EXCLUDED.news_count, "
                "changed_at = EXCLUDED.changed_at, changed_by = EXCLUDED.changed_by",
                (switches.news, switches.news_count, by_whom[:200]),
            )

    def shown(self) -> Shown:
        """Read only, one connection and one snapshot (a save in between cannot mix old
        and new); the items as stored (the GUI picks what applies to this installation)."""
        with closing(self._connect()) as conn, conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute("SELECT news, news_count FROM news.setting WHERE id = 1")
            setting = cur.fetchone()
            cur.execute(
                "SELECT last_attempt_at, last_result, last_success_at, expires, latest "
                "FROM news.feed_state WHERE id = 1"
            )
            row = cur.fetchone()
            cur.execute(
                "SELECT id, severity, editions, versions, published, expires, title, body_md "
                "FROM news.item ORDER BY published DESC, id"
            )
            items = tuple(
                Item(r[0], r[1], tuple(r[2]), r[3], r[4], r[5], _texts(r[6]), _texts(r[7]))
                for r in cur.fetchall()
            )
        switches = Switches(bool(setting[0]), bool(setting[1])) if setting else Switches()
        if row is None:
            return Shown(items=items, switches=switches)
        return Shown(row[0], row[1], row[2], row[3], _texts(row[4]), items, switches)


def _texts(value: Any) -> dict[str, str]:
    data = json.loads(value) if isinstance(value, str | bytes) else value
    return {str(k): str(v) for k, v in (data or {}).items()}


def _check_still_trusted(cur: Any, feed: Feed) -> None:
    cur.execute("SELECT 1 FROM news.revoked_key WHERE key_name = %s", (feed.key_name,))
    if cur.fetchone() is not None:
        raise StaleAttemptError(f"key {feed.key_name} was revoked meanwhile")
    cur.execute("SELECT max_seq, sha256 FROM news.key_state WHERE key_name = %s", (feed.key_name,))
    row = cur.fetchone()
    if row is not None and (
        int(row[0]) > feed.seq or (int(row[0]) == feed.seq and row[1] != feed.sha256)
    ):
        raise StaleAttemptError("a newer file was stored meanwhile")


def _persisted(state: State) -> State:
    """The part of the schedule that is stored (the slot lives in memory only)."""
    return State(*_state_row(state))


def _state_row(state: State) -> tuple[Any, ...]:
    return (
        state.first_due,
        state.done_day,
        state.counted_day,
        state.failures,
        state.failure_day,
        state.retry_at,
    )
