"""The time zone on the admin page Analysis parameters (ADR 108 part 2)."""

from __future__ import annotations

from typing import Any

import httpx2
import pytest

from hacore import timezone as tz
from xomtra_mcp.admin.analysis import MemorySettingsStore
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.audit import AuditError, MemoryAuditSink

BASE = "https://xomtra.lan"
ORIGIN = {"origin": BASE}


class Stored:
    """The database side: what setup.time_zone() reports and time_zone_choose() records."""

    def __init__(self) -> None:
        self.stored = tz.Stored(ha="Europe/Prague")
        self.chosen: list[tuple[str | None, str]] = []
        self.fail = False

    def effective(self) -> tz.Effective:
        return tz.resolve(
            admin=None if self.stored.setting_source == "upgrade" else self.stored.setting,
            env=None,
            pin=self.stored.setting if self.stored.setting_source == "upgrade" else None,
            ha=self.stored.ha,
            os_tz=None,
        )

    def choose(self, name: str | None, by: str) -> bool:
        if self.fail:
            raise tz.StoreError("Stored time zone unavailable: test")
        self.chosen.append((name, by))
        self.stored = tz.Stored(name, "admin", self.stored.ha)
        return True


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Stored:
    stored = Stored()
    monkeypatch.setattr(AdminSettings, "time_zone", lambda self: stored.effective())
    monkeypatch.setattr(AdminSettings, "time_zone_stored", lambda self: stored.stored)
    monkeypatch.setattr(
        AdminSettings, "choose_time_zone", lambda self, name, by: stored.choose(name, by)
    )
    return stored


def client(audit: MemoryAuditSink) -> httpx2.AsyncClient:
    app = AdminApp(
        AdminSettings(auth_mode="none", base_url=BASE),
        data=None,
        audit=audit,
        analysis=MemorySettingsStore(),
    ).build()
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


async def test_the_page_names_the_time_zone_and_its_source(db: Stored) -> None:
    async with client(MemoryAuditSink()) as c:
        page = (await c.get("/admin/analysis")).text
    assert "<bdi>Europe/Prague</bdi></b> (source: Home Assistant)" in page
    assert "<option value='Asia/Tokyo'>" in page
    assert "localtime" not in page
    assert "posix/" not in page
    assert "Follow Home Assistant" not in page  # nothing chosen yet


async def test_choose_and_follow_home_assistant_again(db: Stored) -> None:
    audit = MemoryAuditSink()
    async with client(audit) as c:
        done = await c.post(
            "/admin/analysis/time-zone",
            data={"time_zone": " Asia/Tokyo ", "reason": "moved", "action": "save"},
            headers=ORIGIN,
        )
        assert done.status_code == 303
        page = (await c.get("/admin/analysis")).text
        assert "(source: chosen on this page)" in page
        assert "Follow Home Assistant" in page
        back = await c.post("/admin/analysis/time-zone", data={"action": "follow"}, headers=ORIGIN)
        assert back.status_code == 303
    assert [name for name, _ in db.chosen] == ["Asia/Tokyo", None]
    tools = [(r.tool, r.arguments) for r in audit.records]
    assert ("admin:time_zone_setting", {"time_zone": "Asia/Tokyo", "reason": "moved"}) in tools
    assert ("admin:time_zone_setting", {"time_zone": None, "reason": None}) in tools


async def test_the_upgrade_pin_can_be_removed(db: Stored) -> None:
    db.stored = tz.Stored("UTC", "upgrade", "Europe/Prague")
    async with client(MemoryAuditSink()) as c:
        page = (await c.get("/admin/analysis")).text
        assert "(source: kept at UTC after the upgrade, as before)" in page
        assert "Follow Home Assistant" in page
        await c.post("/admin/analysis/time-zone", data={"action": "follow"}, headers=ORIGIN)
    assert db.effective() == tz.Effective("Europe/Prague", "ha")


@pytest.mark.parametrize(
    "name", ["", "Mars/Olympus", "localtime", "posix/Europe/Prague", "../etc/passwd", "x" * 65]
)
async def test_no_zone_is_refused(db: Stored, name: str) -> None:
    async with client(MemoryAuditSink()) as c:
        bad = await c.post(
            "/admin/analysis/time-zone", data={"time_zone": name, "action": "save"}, headers=ORIGIN
        )
    assert bad.status_code == 400
    assert "Not an IANA time zone name" in bad.text
    assert db.chosen == []


async def test_unknown_action_and_cross_site_post_change_nothing(db: Stored) -> None:
    async with client(MemoryAuditSink()) as c:
        odd = await c.post(
            "/admin/analysis/time-zone", data={"action": "drop", "time_zone": "UTC"}, headers=ORIGIN
        )
        cross = await c.post(
            "/admin/analysis/time-zone",
            data={"action": "save", "time_zone": "UTC"},
            headers={"origin": "https://evil.example"},
        )
    assert odd.status_code == 400
    assert cross.status_code == 403
    assert db.chosen == []


async def test_an_unavailable_store_or_audit_is_reported(
    db: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.fail = True
    async with client(MemoryAuditSink()) as c:
        down = await c.post(
            "/admin/analysis/time-zone", data={"action": "save", "time_zone": "UTC"}, headers=ORIGIN
        )
    assert down.status_code == 503

    db.fail = False
    audit = MemoryAuditSink()

    async def broken(_record: Any) -> None:
        raise AuditError("audit down")

    monkeypatch.setattr(audit, "write", broken)
    async with client(audit) as c:
        down = await c.post(
            "/admin/analysis/time-zone", data={"action": "save", "time_zone": "UTC"}, headers=ORIGIN
        )
    assert down.status_code == 503
    assert db.chosen == []  # no choice without its audit record


async def test_a_failed_store_is_audited_as_an_error(db: Stored) -> None:
    db.fail = True
    audit = MemoryAuditSink()
    async with client(audit) as c:
        await c.post(
            "/admin/analysis/time-zone", data={"action": "save", "time_zone": "UTC"}, headers=ORIGIN
        )
    outcomes = [r.outcome for r in audit.records if r.tool == "admin:time_zone_setting"]
    assert outcomes == ["ok", "error"]


async def test_a_name_the_database_does_not_know_is_refused(
    db: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unknown(self: Any, name: str | None, by: str) -> bool:
        raise ValueError("a time zone name the database does not know")

    monkeypatch.setattr(AdminSettings, "choose_time_zone", unknown)
    async with client(MemoryAuditSink()) as c:
        bad = await c.post(
            "/admin/analysis/time-zone", data={"action": "save", "time_zone": "UTC"}, headers=ORIGIN
        )
    assert bad.status_code == 400
    assert "the database does not know" in bad.text


def test_the_page_offers_zones_not_old_links() -> None:
    from xomtra_mcp.admin.time_zone import zone_names

    names = set(zone_names())
    assert "Europe/Kyiv" in names
    assert "Europe/Prague" in names
    assert "US/Eastern" not in names
