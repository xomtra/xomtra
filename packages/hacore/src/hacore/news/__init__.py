"""News channel of xomtra (ADR 075): signed news from news.xomtra.com, shown in the admin.

Only the admin GUI uses this package. Nothing from it goes to a model, the MCP server or
the ingest (ADR 075 §6). :func:`attempt` is one download: fetch both files, verify the
signature before parsing, check the file and store it, or keep the last valid state.
"""

from __future__ import annotations

import logging
import urllib.request
from collections.abc import Mapping
from datetime import datetime
from typing import Protocol

from hacore.news.feed import Feed, FeedError, Trust, accept
from hacore.news.fetch import FetchError, download
from hacore.news.keys import pinned
from hacore.news.minisign import PublicKey, SignatureError
from hacore.news.schedule import State, after_attempt, send_count_mark
from hacore.news.store import StaleAttemptError

logger = logging.getLogger(__name__)


class NewsStore(Protocol):
    def load(self, initial: State) -> tuple[State, Trust]: ...

    def save_attempt(
        self,
        state: State,
        now: datetime,
        result: str,
        feed: Feed | None = None,
        *,
        expected: State | None = None,
    ) -> None: ...


def attempt(
    store: NewsStore,
    initial: State,
    now: datetime,
    *,
    version: str,
    edition: str,
    count_enabled: bool,
    keys: Mapping[bytes, PublicKey] | None = None,
    open_: urllib.request.OpenerDirector | None = None,
    checked: State | None = None,
) -> tuple[State, str]:
    """One attempt; returns the new state and its result (a rule, never content).

    Nothing raises (ADR 075 §9). Without the stored trust nothing is downloaded: a
    rollback could not be detected; nor without storing the attempt first, so restarts
    cannot repeat it.
    """
    try:
        state, trust = store.load(initial)
    except Exception:
        logger.exception("news: state not readable")
        return initial, "store unavailable"
    marked = send_count_mark(state, now, enabled=count_enabled)
    # Fail-closed (ADR 075 §9, maintainer 2026-12-01): first store the attempt as if it
    # failed after an answer (count mark spent, next retry scheduled), so a restart
    # during or after the download cannot repeat it; nothing goes out unless that write
    # succeeded. The final save below replaces it with the real outcome.
    claimed = after_attempt(state, now, ok=False, responded=True, marked=marked)
    try:  # only if no other process claimed an attempt since the load (N215-2)
        # ``checked``: the stored state the caller decided on (its daily gate); a change
        # since then (another process finished an attempt) means no download either.
        store.save_attempt(claimed, now, "attempt started", expected=checked or state)
    except StaleAttemptError:
        logger.warning("news: another attempt was stored meanwhile, nothing downloaded")
        return state, "attempt taken by another process"
    except Exception:
        logger.exception("news: state not writable, nothing downloaded")
        return state, "store failed"
    feed: Feed | None = None
    responded = False
    try:
        files = download(version, edition, count=marked, open_=open_)
        responded = True
        feed = accept(files.feed, files.signature, pinned() if keys is None else keys, trust, now)
        result = f"ok seq={feed.seq} key={feed.key_name}"
    except FetchError as exc:
        responded = exc.responded
        result = f"download failed: {exc}"
    except (FeedError, SignatureError) as exc:
        result = f"refused: {exc}"
    except Exception:  # fail-safe (ADR 075 §9): nothing leaves the job
        logger.exception("news: unexpected error")
        result = "refused: internal error"
    state = after_attempt(state, now, ok=feed is not None, responded=responded, marked=marked)
    try:
        store.save_attempt(state, now, result, feed)
    except Exception:  # the next attempt loads the last stored state again
        logger.exception("news: state not stored")
        return state, "store failed"
    return state, result
