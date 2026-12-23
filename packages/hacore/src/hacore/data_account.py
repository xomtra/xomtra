"""xomtra's own Home Assistant account (the data account) must not be an administrator.

A stolen data token of an administrator controls the whole house; the data account
needs no administrator rights to read the history (ADR 126 D). Every service opens its
connections with the data token through :func:`data_connection`, which asks Home
Assistant who the token belongs to (``auth/current_user``) before anything else is read
and refuses an administrator or owner. An hour after that the connection asks again
before its next command, whatever it is doing (live stream, catch-up, a long backfill).
A check without a clear answer refuses this connection too; the caller tries again.

The add-on reads Home Assistant through the Supervisor and is not checked.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from hacore.client import DEFAULT_TIMEOUT, HAClient
from hacore.edition import Edition, edition_from_env
from hacore.errors import HACommandError, HAError

#: How often a connection checks the data account again.
CHECK_SECONDS = 3600.0


class DataAccountError(HAError):
    """xomtra does not use this connection because of the rights of its account."""


class DataAccountAdminError(DataAccountError):
    """The data account is an administrator or the owner of Home Assistant."""

    def __init__(self) -> None:
        super().__init__(
            "xomtra's Home Assistant account is an administrator of Home Assistant, so "
            "xomtra does not use its token (ADR 126). Create a long-lived access token of a "
            "user without administrator rights and enter it in the admin GUI (Home "
            "Assistant > Connection) or in XOMTRA_HA_TOKEN"
        )


class DataAccountUnknownError(DataAccountError):
    """Home Assistant did not say who the token belongs to."""

    def __init__(self) -> None:
        super().__init__("The rights of xomtra's Home Assistant account could not be checked")


@dataclass(frozen=True, slots=True)
class DataAccount:
    """The HA user behind the data token, as ``auth/current_user`` reports it."""

    name: str
    is_admin: bool
    is_owner: bool

    @property
    def privileged(self) -> bool:
        return self.is_admin or self.is_owner

    @classmethod
    def from_reply(cls, reply: Any) -> DataAccount | None:
        if not isinstance(reply, dict):
            return None
        # Fail-closed: a flag HA does not send as a JSON boolean counts as set.
        return cls(
            name=str(reply.get("name") or ""),
            is_admin=reply.get("is_admin") is not False,
            is_owner=reply.get("is_owner") is not False,
        )


def through_supervisor(url: str) -> bool:
    """The add-on's connection: the Supervisor's token, not a data account of xomtra.

    Only in the add-on's edition, and only if the host is exactly ``supervisor`` and the
    path starts with ``/core``: neither the address nor the edition alone is enough."""
    if edition_from_env() is not Edition.LITE:
        return False
    parts = urlsplit(url)
    return parts.hostname == "supervisor" and (parts.path + "/").startswith("/core/")


async def require_plain_account(ha: HAClient, url: str) -> None:
    """Raise :class:`DataAccountError` unless the account behind the connection is known
    to have no administrator rights. A lost connection raises its own error."""
    if through_supervisor(url):
        return
    try:
        account = DataAccount.from_reply(await ha.send_command("auth/current_user"))
    except HACommandError as err:
        raise DataAccountUnknownError from err
    if account is None:
        raise DataAccountUnknownError
    if account.privileged:
        raise DataAccountAdminError


class _Recheck:
    """Checks the account again once ``every`` seconds have passed since the last good
    check. Commands sent meanwhile wait for the answer; a refusal is not forgotten."""

    def __init__(self, ha: HAClient, url: str, every: float) -> None:
        self._ha, self._url, self._every = ha, url, every
        self._checked = time.monotonic()
        self._lock = asyncio.Lock()

    def _due(self) -> bool:
        return time.monotonic() - self._checked >= self._every

    async def __call__(self) -> None:
        if not self._due():
            return
        async with self._lock:
            if self._due():
                asked = time.monotonic()
                await require_plain_account(self._ha, self._url)
                self._checked = asked


@asynccontextmanager
async def data_connection(
    url: str,
    token: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,  # noqa: ASYNC109 - passed on to HAClient
    check_every: float = CHECK_SECONDS,
) -> AsyncIterator[HAClient]:
    """The only way to connect with the data token: refuses an administrator's account,
    at the start and again every ``check_every`` seconds."""
    async with HAClient(url, token, timeout=timeout) as ha:
        recheck = _Recheck(ha, url, check_every)
        await require_plain_account(ha, url)
        ha.guard = recheck
        yield ha
