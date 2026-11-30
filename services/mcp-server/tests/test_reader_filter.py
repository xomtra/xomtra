"""What the Reader does not see, set in the admin GUI (ADR 097)."""

from typing import Any

import httpx2
import pytest

from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.reader import defaults
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.policy import Policy
from xomtra_mcp.reader_filter import (
    CachedReaderFilter,
    MemoryReaderFilterStore,
    ReaderFilter,
    ReaderFilterError,
)
from xomtra_mcp.tokens import MemoryTokenStore

BASE = "https://xomtra.lan"
ORIGIN = {"origin": BASE}
POLICY = Policy.load()


def test_setting_round_trip_and_validation() -> None:
    value = ReaderFilter.build(
        ["person.*", "*_location", "sensor.x", "person.*"],
        ["device_tracker.phone"],
        False,
        ["states", "entities"],
        "500",
    )
    assert value.deny == ("*_location", "person.*", "sensor.x")
    assert value.domains == ("person",)
    assert value.patterns == ("*_location",)
    assert value.entities == ("sensor.x",)
    assert ReaderFilter.from_json(value.to_json()) == value
    assert ReaderFilter.from_json({"deny": []}).views is None  # older rows: from the file
    for bad in (
        {"deny": ["x'; drop"]},
        {"deny": [], "allow": ["person.*"]},
        {"deny": [], "views": ["secrets"]},
        {"deny": [], "max_rows": 1_000_000},
    ):
        with pytest.raises(ReaderFilterError):
            ReaderFilter.from_json(bad)


def test_defaults_follow_the_policy_file() -> None:
    base = defaults(POLICY)
    assert "person" in base.domains
    assert "*_location" in base.patterns
    assert base.hide_attributes
    assert base.views is not None
    assert "catalog_drift" not in base.views
    assert base.max_rows == 1000


def test_cache_fails_closed_until_the_first_read() -> None:
    def down() -> dict[str, ReaderFilter]:
        raise RuntimeError("down")

    assert CachedReaderFilter(down).current() is None


def test_cache_keeps_the_last_value_when_the_store_fails() -> None:
    calls: list[int] = []
    value = {"xomtra.Reader": ReaderFilter.build(["person.*"])}

    def source() -> dict[str, ReaderFilter]:
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("down")
        return value

    cached = CachedReaderFilter(source, ttl=0)
    assert cached.current() == value
    assert cached.current() == value  # store down: the last value stays
    assert CachedReaderFilter(None).current() == {}


def client_for(
    store: MemoryReaderFilterStore, audit: MemoryAuditSink, **kwargs: Any
) -> httpx2.AsyncClient:
    app = AdminApp(
        AdminSettings(auth_mode="none", base_url=BASE),
        data=None,
        audit=audit,
        reader_filter=store,
        **kwargs,
    ).build()
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


async def post(client: httpx2.AsyncClient, **data: str) -> Any:
    return await client.post("/admin/reader", data=data, headers=ORIGIN)


async def test_page_save_exceptions_and_reset() -> None:
    store, audit = MemoryReaderFilterStore(), MemoryAuditSink()
    async with client_for(store, audit) as client:
        shown = await client.get("/admin/roles/xomtra.Reader")
        assert shown.status_code == 200
        assert "The defaults are in force." in shown.text
        assert "name='d:person' value=1 aria-label" in shown.text  # hidden: not ticked
        assert "name='ld:person' value=1" in shown.text
        assert "hidden by default" in shown.text

        # The Reader may read device_tracker, lock and the geocoded pattern; person and
        # zone stay hidden; attributes readable; fewer rows.
        form = {
            "action": "save",
            "ld:person": "1",
            "ld:zone": "1",
            "ld:device_tracker": "1",
            "d:device_tracker": "1",
            "ld:lock": "1",
            "d:lock": "1",
            "lp:*_location": "1",
            "lp:*_geocoded_location": "1",
            "p:*_geocoded_location": "1",
            "show_attributes": "1",
            "v:entities": "1",
            "v:states": "1",
            "max_rows": "200",
            "reason": "presence for the kids",
        }
        saved_resp = await post(client, **form)
        assert saved_resp.status_code == 303
        assert saved_resp.headers["location"].endswith("/roles/xomtra.Reader")
        saved = store.current()
        assert saved is not None
        assert saved.domains == ("person", "zone")
        assert saved.patterns == ("*_location",)
        assert not saved.hide_attributes
        assert saved.views == ("entities", "states")
        assert saved.max_rows == 200
        assert saved.known_domains == ("device_tracker", "lock", "person", "zone")
        assert store.changes[-1].reason == "presence for the kids"

        assert (await post(client, action="show", entity="person.jana")).status_code == 303
        assert (await post(client, action="hide", entity="sensor.secret")).status_code == 303
        saved = store.current()
        assert saved is not None
        assert saved.allow == ("person.jana",)
        assert saved.entities == ("sensor.secret",)
        # Saving the domains keeps the single entities.
        assert (await post(client, **form)).status_code == 303
        assert store.current().entities == ("sensor.secret",)  # type: ignore[union-attr]
        assert (await post(client, action="remove", entity="person.jana")).status_code == 303
        assert store.current().allow == ()  # type: ignore[union-attr]

        page = await client.get("/admin/roles/xomtra.Reader")
        assert "presence for the kids" in page.text
        assert "<code>sensor.secret</code>" in page.text

        bad = await post(client, action="hide", entity="person.*")
        assert bad.status_code == 400
        bad = await post(client, **(form | {"max_rows": "x"}))
        assert bad.status_code == 400
        bad = await post(client, **(form | {"lp:x'; drop": "1"}))
        assert bad.status_code == 400

        assert (await post(client, action="reset")).status_code == 303
        assert store.current() is None
    tools = [r.tool for r in audit.records]
    assert tools.count("admin:reader_filter") == 6
    assert "admin:reader" in tools


async def test_token_form_offers_reader_first() -> None:
    """The role choice is short; what the Reader sees is on its own page (MCP roles)."""
    store, audit = MemoryReaderFilterStore(), MemoryAuditSink()
    settings = AdminSettings(auth_mode="none", base_url=BASE, access_mode="local")
    app = AdminApp(
        settings, data=None, audit=audit, reader_filter=store, tokens=MemoryTokenStore()
    ).build()
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE) as c:
        page = (await c.get("/admin/tokens")).text
        assert "name=role value=xomtra.Reader checked" in page
        assert "name=role value=xomtra.Admin>" in page
        assert "If it leaks, an Admin token reveals more." in page
        assert "href='/admin/roles/xomtra.Reader'>What the Reader sees</a>" in page
        assert "<code>person</code>" not in page  # no list of hidden domains here


async def test_mcp_fails_closed_until_the_settings_are_read() -> None:
    from fastmcp import Client

    from xomtra_mcp.config import Settings
    from xomtra_mcp.server import create_server

    def down() -> dict[str, ReaderFilter]:
        raise RuntimeError("down")

    async def tools(roles: list[str], source: Any) -> set[str]:
        settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=roles)  # type: ignore[arg-type]
        srv = create_server(
            settings, audit=MemoryAuditSink(), reader_filter=CachedReaderFilter(source)
        )
        async with Client(srv) as client:
            return {t.name for t in await client.list_tools()}

    assert await tools(["xomtra.Reader"], down) == {"whoami"}
    assert "server_info" in await tools(["xomtra.Reader"], dict)
    assert "server_info" in await tools(["xomtra.Admin"], down)  # Admin is not filtered
