"""xomtra's own Home Assistant account (the data account) must not be an administrator.

A stolen data token of an administrator controls the whole house; the data account
needs no administrator rights to read the history (ADR 126 D). Every service checks the
account with ``auth/current_user`` when it connects with the data token, and a long-lived
connection again every hour. In this release the check only warns (two-step rollout,
ADR 126 D): the services keep running; a later release refuses the connection.

The add-on reads Home Assistant through the Supervisor and is not checked.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from hacore.client import HAClient
from hacore.errors import HAError

logger = logging.getLogger(__name__)

#: How often a long-lived connection checks the data account again.
CHECK_SECONDS = 3600.0

WARNING = (
    "xomtra's Home Assistant account is an administrator of Home Assistant. Its token "
    "would control the whole house if it leaked. Create a user without administrator "
    "rights in Home Assistant, sign in as that user, create a long-lived access token "
    "and enter it in the admin GUI (Home Assistant > Connection) or in XOMTRA_HA_TOKEN. "
    "A later release of xomtra refuses an administrator's token."
)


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

    The host must be exactly ``supervisor`` and the path start with ``/core`` (a
    substring of another URL is not enough)."""
    parts = urlsplit(url)
    return parts.hostname == "supervisor" and (parts.path + "/").startswith("/core/")


async def fetch_data_account(ha: HAClient) -> DataAccount | None:
    """The account behind the connection's token; None if HA does not say."""
    return DataAccount.from_reply(await ha.send_command("auth/current_user"))


async def check_data_account(ha: HAClient, url: str) -> DataAccount | None:
    """Fetch the data account and log :data:`WARNING` if it is an administrator.

    Never raises for an HA error (the check must not stop the ingest in this release);
    returns None if not checked.
    """
    if through_supervisor(url):
        return None
    try:
        account = await fetch_data_account(ha)
    except (HAError, TimeoutError, OSError) as err:
        logger.info("The data account of Home Assistant could not be checked: %s", err)
        return None
    if account is not None and account.privileged:
        warn_privileged()
    return account


_last_warning: float | None = None


def warn_privileged() -> None:
    """The warning at most once per :data:`CHECK_SECONDS` and process (every connect,
    page view and periodic check finds the same account)."""
    global _last_warning  # noqa: PLW0603 - one rate limit per process
    now = time.monotonic()
    if _last_warning is None or now - _last_warning >= CHECK_SECONDS:
        _last_warning = now
        logger.warning(WARNING)
