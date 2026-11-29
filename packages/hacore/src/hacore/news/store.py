"""State of the news channel in the audit database, schema ``news`` (migration 0004).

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
from datetime import datetime
from typing import Any

from hacore.news.feed import Feed, Trust
from hacore.news.schedule import State

Connect = Callable[[], Any]

_STATE_COLUMNS = "first_due, done_day, counted_day, failures, failure_day, retry_at"


class StaleAttemptError(RuntimeError):
    """Another attempt stored a newer trust since this one loaded it."""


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
        self, state: State, now: datetime, result: str, feed: Feed | None = None
    ) -> None:
        """Store the schedule and the result; with ``feed`` also the accepted file."""
        with closing(self._connect()) as conn, conn, conn.cursor() as cur:
            # Serializes overlapping attempts; the checks below see what the other committed.
            cur.execute("SELECT 1 FROM news.feed_state WHERE id = 1 FOR UPDATE")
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


def _state_row(state: State) -> tuple[Any, ...]:
    return (
        state.first_due,
        state.done_day,
        state.counted_day,
        state.failures,
        state.failure_day,
        state.retry_at,
    )
