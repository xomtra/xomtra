"""Connector sign-ins in tests (ADR 126 C, RM-043 PR 4a-1).

A connector is recorded only while its authorization code is exchanged, with the
callback of that sign-in, and starts pending. Tests of other rules sign in through
:func:`signing_in` and use :class:`ConfirmingAccessStore`, whose new connectors are
confirmed at once with the owner's role, as every connector was before PR 4a-1.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from xomtra_mcp import ha_auth
from xomtra_mcp.access import ADMIN, MemoryAccessStore, SessionInfo

CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@contextmanager
def signing_in(callback: str | None = CALLBACK) -> Iterator[None]:
    """As HomeAssistantProvider.exchange_authorization_code: the callback in use."""
    reset = ha_auth._CALLBACK.set(callback)
    try:
        yield
    finally:
        ha_auth._CALLBACK.reset(reset)


class ConfirmingAccessStore(MemoryAccessStore):
    """A memory store whose new connectors are confirmed (stored role Admin = the
    owner's role), for tests that are not about the confirmation."""

    def session_touch(self, session_id: str, *args: Any, **kwargs: Any) -> SessionInfo:
        new = session_id not in self.rows
        row = super().session_touch(session_id, *args, **kwargs)
        if new:
            stored = self.rows[session_id]
            stored.state, stored.role = "confirmed", ADMIN
            row.state, row.role = "confirmed", ADMIN
        return row
