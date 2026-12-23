"""Independent negative tests of ADR 126 D at the connection (RM-043 PR 1, #261).

Written by another session than the change (ADR 104) for release N, where an
administrator's or owner's data token was only warned about. The cases are unchanged;
the author of the enforcing change (release N+1) switched the expected result from
"warned, goes on" to "refused". New independent tests of the refusal come on top.

Finding N261-3 (the Supervisor connection is told from the URL by a substring) was
fixed in the PR; its test now passes.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from hacore.client import HAClient
from hacore.data_account import (
    DataAccountAdminError,
    DataAccountUnknownError,
    data_connection,
    require_plain_account,
    through_supervisor,
)
from hacore.errors import HAError
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

PRIVILEGED = [
    {"id": "x", "name": "xomtra", "is_admin": True, "is_owner": False},
    {"id": "x", "name": "xomtra", "is_admin": False, "is_owner": True},
    {"id": "x", "name": "xomtra", "is_admin": True, "is_owner": True},
]


def own_logs(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("hacore"))


def kinds(fake: FakeHA) -> list[str]:
    return [m["type"] for m in fake.received]


async def read_states(url: str) -> Any:
    async with data_connection(url, VALID_TOKEN) as ha:
        return await ha.get_states()


@pytest.mark.parametrize("account", PRIVILEGED, ids=["admin", "owner", "both"])
async def test_privileged_account_is_refused(
    fake_ha: tuple[FakeHA, str], caplog: pytest.LogCaptureFixture, account: dict[str, Any]
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = account
    with caplog.at_level(logging.DEBUG, logger="hacore"), pytest.raises(DataAccountAdminError):
        await read_states(url)
    assert kinds(fake) == ["auth/current_user"]
    assert VALID_TOKEN not in own_logs(caplog)


@pytest.mark.parametrize(
    "broken",
    [
        ("error", ("unauthorized", "Unauthorized")),
        ("error", ("unknown_command", "Unknown command.")),
        ("result", None),
        ("result", ["is_admin", True]),
        ("result", "admin"),
    ],
    ids=["unauthorized", "unknown-command", "none", "list", "string"],
)
async def test_failed_or_odd_check_refuses(
    fake_ha: tuple[FakeHA, str], broken: tuple[str, Any]
) -> None:
    fake, url = fake_ha
    kind, value = broken
    if kind == "error":
        fake.errors["auth/current_user"] = value
    else:
        fake.results["auth/current_user"] = value
    with pytest.raises(DataAccountUnknownError):
        await read_states(url)
    assert kinds(fake) == ["auth/current_user"]


@pytest.mark.parametrize(
    "reply",
    [
        {"id": "x", "is_admin": "true", "is_owner": False},
        {"id": "x", "is_admin": False, "is_owner": 1},
        {"id": "x", "is_admin": None, "is_owner": False},
        {"id": "x", "is_owner": False},
        {"id": "x"},
    ],
    ids=["admin-string", "owner-int", "admin-null", "admin-missing", "both-missing"],
)
async def test_unclear_flags_count_as_privileged(
    fake_ha: tuple[FakeHA, str], reply: dict[str, Any]
) -> None:
    """Fail-closed flags (review round 1 of #261): a flag that is missing or not a JSON
    bool counts as set."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = reply
    with pytest.raises(DataAccountAdminError):
        await read_states(url)
    assert kinds(fake) == ["auth/current_user"]


async def test_connection_lost_during_the_check_hands_out_nothing(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha

    def drop(_: dict[str, Any]) -> Any:
        asyncio.get_running_loop().create_task(fake.drop_connections())
        return {"id": "x", "is_admin": True}

    fake.handlers["auth/current_user"] = drop
    with pytest.raises(HAError):  # whatever arrives first
        await read_states(url)
    assert kinds(fake) == ["auth/current_user"]


@pytest.mark.parametrize("supervisor", ["http://supervisor/core", "ws://supervisor/core/websocket"])
async def test_supervisor_connection_is_not_checked(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch, supervisor: str
) -> None:
    """The add-on's connection uses the Supervisor's token: no auth/current_user at all,
    even if HA would call that user an administrator."""
    fake, url = fake_ha
    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    fake.results["auth/current_user"] = {"id": "s", "is_admin": True, "is_owner": True}
    async with HAClient(url, VALID_TOKEN) as ha:
        await require_plain_account(ha, supervisor)
    assert kinds(fake) == []


@pytest.mark.parametrize("edition", ["full", "lite"])
@pytest.mark.parametrize(
    "url",
    [
        "http://ha.example.org:8123",
        "https://ha.example.org",
        "http://supervisor.example.org/core",
        "http://192.0.2.10:8123/core",
    ],
)
def test_compose_addresses_are_checked(
    monkeypatch: pytest.MonkeyPatch, url: str, edition: str
) -> None:
    monkeypatch.setenv("XOMTRA_EDITION", edition)
    assert not through_supervisor(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://ha.example.org:8123/?x=://supervisor/core",
        "http://ha.example.org:8123/#://supervisor/core",
        "http://ha.example.org:8123/proxy/http://supervisor/core",
    ],
)
def test_supervisor_is_told_by_host_not_substring(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    assert not through_supervisor(url)
