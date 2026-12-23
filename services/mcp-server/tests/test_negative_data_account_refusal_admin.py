"""Independent negative tests of the refused data account in the admin GUI (ADR 126 D, #388).

Written by another session than the change (ADR 104): an account promoted between two
steps of the setup or of a reset, an installation that already runs with an
administrator's token, and the token in pages, audit and logs.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from hacore import data_account
from hacore.client import HAClient
from hacore.ha_connection import HAConnection
from hacore.ha_instance import Identity, fingerprint
from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.admin import app as app_module
from xomtra_mcp.admin import diagnostics
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.instance import MemoryAdminInstanceStore
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.ha_auth import HAUserDirectory
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha

BASE = "https://192.0.2.10"
CHECK = "auth/current_user"
PLAIN = {"id": "x", "name": "xomtra", "is_admin": False, "is_owner": False}
ADMIN = {"id": "x", "name": "xomtra", "is_admin": True, "is_owner": False}
REFUSED = "belongs to an administrator of Home Assistant"


class Resolver:
    from_env = False
    storable = True

    def __init__(self, current: HAConnection | None) -> None:
        self.current = current

    def get(self) -> HAConnection | None:
        return self.current

    def invalidate(self) -> None:
        pass


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as (fake, url):
        fake.results["get_config"] = {"location_name": "Cabin", "version": "2026.11.0"}
        for registry in ("floor", "area", "label"):
            fake.results[f"config/{registry}_registry/list"] = []
        fake.results["config/device_registry/list"] = [{"id": "dev-x"}]
        fake.results["config/entity_registry/list"] = [{"id": "e", "entity_id": "sensor.x"}]
        yield fake, url


class Gui:
    """The admin GUI of an installation whose data belong to another instance."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, current: HAConnection | None) -> None:
        self.saved: list[str] = []
        self.wiped = 0
        self.audit = MemoryAuditSink()
        store = MemoryAdminInstanceStore()
        store.bind(Identity(fingerprint(["dev-a"]), "Home"), "http://home:8123", "connect", "x")

        def save(_dsn: str, _key: str, url: str, _token: str, **_: Any) -> None:
            self.saved.append(url)

        def wipe() -> dict[str, Any]:
            self.wiped += 1
            return {}

        monkeypatch.setattr(app_module, "save_connection", save)
        access = MemoryAccessStore()
        access.ha_user_seen("u1", "alex", True)
        self.admin = AdminApp(
            AdminSettings(
                auth_mode="ha",
                access_mode="local",
                base_url=BASE,  # type: ignore[arg-type]
                admin_session_key=SecretStr("s" * 40),
                settings_key=SecretStr("k" * 40),
                audit_pg_host="postgres",
                audit_admin_password=SecretStr("pw"),
            ),
            data=None,
            audit=self.audit,
            instances=store,
            access=access,
            wipe=wipe,
            reset_grace=0,
        )
        self.admin.ha = Resolver(current)  # type: ignore[assignment]
        self.app = self.admin.build()

    async def client(self) -> httpx2.AsyncClient:
        user = {"sub": "u1", "name": "alex", "roles": ["xomtra.Admin"], "idp": "ha"}
        cookies = {SESSION_COOKIE: await self.admin.start_session(user)}
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url=BASE, cookies=cookies
        )


def logs(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(
        r.getMessage() for r in caplog.records if not r.name.startswith("websockets.server")
    )


async def test_promoted_between_the_two_reads_of_the_setup(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url = fake_ha
    accounts = iter([PLAIN])
    fake.handlers[CHECK] = lambda _msg: next(accounts, ADMIN)
    gui = Gui(monkeypatch, None)
    async with await gui.client() as client:
        done = await client.post("/admin/setup", data={"url": url, "token": VALID_TOKEN})
    assert done.status_code == 502, done.text
    assert "is connected" not in done.text
    assert "name=pending" not in done.text
    assert REFUSED in done.text  # finding N388-1: the reason, not "try again"
    assert VALID_TOKEN not in done.text + repr(gui.audit.records)
    refused = [r for r in gui.audit.records if r.tool == "admin:setup"]
    assert [(r.decision, r.outcome) for r in refused] == [("denied", "denied")]
    assert gui.saved == []


async def test_promoted_between_the_question_and_the_reset(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sealed connection of the question was checked once; every step checks again."""
    fake, url = fake_ha
    gui = Gui(monkeypatch, HAConnection("http://home:8123", "old", "stored"))
    async with await gui.client() as client:
        asked = await client.post("/admin/setup", data={"url": url, "token": VALID_TOKEN})
        found = re.search(r"name=pending value='([^']+)'", asked.text)
        assert found, asked.text
        fake.results[CHECK] = ADMIN
        for step in ("ask", "backup", "final", "run"):
            page = await client.post(
                "/admin/instance/reset",
                data={
                    "step": step,
                    "pending": found.group(1),
                    "backup": "none",
                    "word": "DELETE",
                },
            )
            assert page.status_code == 502, page.text
            assert REFUSED in page.text  # finding N388-1
            assert "cannot be reached" not in page.text
            assert VALID_TOKEN not in page.text
    assert gui.admin.reset.task is None
    assert gui.wiped == 0
    assert gui.saved == []


async def test_an_installation_with_an_admin_token_keeps_its_gui(
    fake_ha: tuple[FakeHA, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After the upgrade: pages answer and say why, nothing but the check is asked, and
    the stored token cannot be saved again by leaving the field empty."""
    fake, url = fake_ha
    fake.results[CHECK] = ADMIN
    gui = Gui(monkeypatch, HAConnection(url, VALID_TOKEN, "stored"))
    with caplog.at_level(logging.DEBUG):
        async with await gui.client() as client:
            texts = []
            for path in ("/admin/", "/admin/ha", "/admin/setup", "/admin/instance"):
                page = await client.get(path)
                assert page.status_code == 200, path
                texts.append(page.text)
            again = await client.post("/admin/setup", data={"url": url, "token": ""})
            texts.append(again.text)
        report = await diagnostics._home_assistant(gui.admin)
    assert REFUSED in texts[0]
    assert REFUSED in texts[1]
    assert again.status_code == 400
    assert REFUSED in again.text
    assert gui.saved == []
    assert report["data_account_admin"] is True
    assert {m["type"] for m in fake.received} == {CHECK}
    assert VALID_TOKEN not in "".join(texts) + repr(report) + repr(gui.audit.records)
    assert VALID_TOKEN not in logs(caplog)


async def test_an_error_that_echoes_the_token_is_not_shown(
    fake_ha: tuple[FakeHA, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake, url = fake_ha
    fake.errors[CHECK] = ("unauthorized", f"bad token {VALID_TOKEN}")
    gui = Gui(monkeypatch, None)
    with caplog.at_level(logging.DEBUG):
        async with await gui.client() as client:
            done = await client.post("/admin/setup", data={"url": url, "token": VALID_TOKEN})
    assert done.status_code == 400
    assert REFUSED not in done.text
    assert "Home Assistant did not say" in done.text
    assert gui.saved == []
    assert VALID_TOKEN not in done.text + repr(gui.audit.records) + logs(caplog)


async def test_the_user_list_through_the_data_account(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The add-on still lists the users through the Supervisor; the Docker edition does
    not, even with an administrator's token that could."""
    fake, url = fake_ha
    fake.results[CHECK] = ADMIN
    fake.results["config/auth/list"] = [
        {"id": "u1", "name": "Alex", "is_active": True, "group_ids": ["system-admin"]}
    ]

    def supervisor(_address: str, token: str, **kwargs: Any) -> HAClient:
        return HAClient(url, token, **kwargs)

    monkeypatch.setattr(data_account, "HAClient", supervisor)

    async def connection() -> tuple[str, str]:
        return "http://supervisor/core", VALID_TOKEN

    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    users = await HAUserDirectory(connection, cache_seconds=0).users()
    assert users is not None
    assert users["u1"].is_admin
    assert [m["type"] for m in fake.received] == ["config/auth/list"]
    monkeypatch.setenv("XOMTRA_EDITION", "full")
    assert await HAUserDirectory(connection, cache_seconds=0).users() is None
    assert [m["type"] for m in fake.received] == ["config/auth/list", CHECK]
