"""Independent negative tests of the admin view (#403): the menu and the heading come from
the role on every page, also where a route checks the role itself. Written by another
session than the code (ADR 104)."""

from __future__ import annotations

import re

import httpx2
import pytest

from hacore.ha_connection import HAConnection
from xomtra_mcp.admin import bootstrap

from .test_admin_instance import Harness
from .test_admin_menu import ADMIN_MENU, _menu

STORED = HAConnection("http://home:8123", "old", "stored")
ADMIN_ONLY = [item for item in ADMIN_MENU if item != "AI assistants"]


def _heading(page: str) -> str:
    (heading,) = re.findall(r"<h1>([^<]*)</h1>", page)
    return heading


async def _pages(client: httpx2.AsyncClient, **form: str) -> dict[str, httpx2.Response]:
    """The pages of the routes without the role wrapper."""
    return {
        "setup": await client.get("/admin/setup", params=form),
        "refused": await client.post("/admin/setup", data={"url": "no url", **form}),
        "reset": await client.post("/admin/instance/reset", data=form),
        "expired": await client.post("/admin/instance/reset", data={"pending": "x", **form}),
    }


async def test_an_admin_keeps_the_menu_where_the_route_checks_the_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch, STORED)
    async with await harness.client() as client:
        whole = _menu((await client.get("/admin/instance")).text)
        assert set(ADMIN_ONLY) <= set(whole)
        for name, resp in (await _pages(client)).items():
            assert _menu(resp.text) == whole, name
            assert _heading(resp.text) != "My assistants", name


async def test_the_setup_code_gives_no_admin_menu(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever holds the code is not signed in; the page still says what it is about."""
    harness = Harness(monkeypatch, None)
    code = harness.codes.issue(bootstrap.SETUP)
    async with await harness.client(signed_in=False) as client:
        for name, resp in (await _pages(client, code=code)).items():
            assert resp.status_code != 303, name
            assert not set(ADMIN_ONLY) & set(_menu(resp.text)), name
            assert _heading(resp.text) != "My assistants", name


async def test_the_admin_of_one_request_is_not_the_admin_of_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch, STORED)
    async with (
        await harness.client() as admin,
        await harness.client(signed_in=False) as nobody,
    ):
        for _ in range(3):
            await admin.get("/admin/setup")
            for path in ("/admin/signed-out", "/admin/auth/callback"):
                resp = await nobody.get(path)
                if resp.status_code != 303 and "<nav>" in resp.text:
                    assert not set(ADMIN_ONLY) & set(_menu(resp.text)), path
