"""The Home Assistant instance the data belong to, and starting over (ADR 096)."""

import re
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from hacore.ha_connection import HAConnection
from hacore.ha_instance import Identity, fingerprint
from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.admin import app as app_module
from xomtra_mcp.admin import bootstrap, i18n
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.bootstrap import MemoryBootstrapStore
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.instance import (
    CONFIRM_WORDS,
    MemoryAdminInstanceStore,
    ResetFlow,
    Target,
    confirmed,
)
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha

BASE = "https://192.0.2.10"
SESSION_KEY = "s" * 40
HOME = Identity(fingerprint(["dev-a", "ent-1"]), "Home", "2026.11.0")


class MemoryResolver:
    from_env = False
    storable = True

    def __init__(self, current: HAConnection | None) -> None:
        self.current = current

    def get(self) -> HAConnection | None:
        return self.current

    def invalidate(self) -> None:
        pass


@pytest.fixture
async def cabin() -> AsyncIterator[tuple[FakeHA, str]]:
    """Another Home Assistant instance than the one of the data."""
    async with running_fake_ha() as (fake, url):
        fake.results.update(
            {
                "get_config": {"location_name": "Cabin", "version": "2026.11.0"},
                "config/floor_registry/list": [],
                "config/area_registry/list": [],
                "config/label_registry/list": [],
                "config/device_registry/list": [{"id": "dev-x"}],
                "config/entity_registry/list": [{"id": "ent-9", "entity_id": "sensor.x"}],
            }
        )
        yield fake, url


class Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, current: HAConnection | None) -> None:
        self.store = MemoryAdminInstanceStore()
        self.store.bind(HOME, "http://home:8123", "connect", "ingest")
        self.audit = MemoryAuditSink()
        self.saved: list[dict[str, Any]] = []
        self.wiped = 0
        self.resolver = MemoryResolver(current)

        def save(dsn: str, key: str, url: str, token: str, **kw: Any) -> None:
            self.saved.append({"url": url, "token": token, **kw})
            self.resolver.current = HAConnection(url, token, "stored")

        def wipe() -> dict[str, Any]:
            self.wiped += 1
            return {"views": 2, "tables": 9, "schemas": 4}

        monkeypatch.setattr(app_module, "save_connection", save)
        self.settings = AdminSettings(
            auth_mode="ha",
            access_mode="local",
            base_url=BASE,
            admin_session_key=SecretStr(SESSION_KEY),
            settings_key=SecretStr("k" * 40),
            audit_pg_host="postgres",
            audit_admin_password=SecretStr("pw"),
        )
        self.access = MemoryAccessStore()
        self.access.ha_user_seen("u1", "alex", True)
        self.codes = MemoryBootstrapStore()
        self.admin = AdminApp(
            self.settings,
            data=None,
            audit=self.audit,
            instances=self.store,
            access=self.access,
            codes=self.codes,
            wipe=wipe,
            reset_grace=0,
        )
        self.admin.ha = self.resolver  # type: ignore[assignment]
        self.app = self.admin.build()

    async def client(self, *, signed_in: bool = True) -> httpx2.AsyncClient:
        cookies = {}
        if signed_in:
            user = {"sub": "u1", "name": "alex", "roles": ["xomtra.Admin"], "idp": "ha"}
            cookies[SESSION_COOKIE] = await self.admin.start_session(user)
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url=BASE, cookies=cookies
        )


def _pending(html: str) -> str:
    m = re.search(r"name=pending value='([^']+)'", html)
    assert m, html
    return m.group(1)


def test_confirmation_words() -> None:
    assert confirmed("DELETE")
    assert confirmed(" smazat ")
    assert confirmed("löschen")
    assert confirmed("usuń")
    assert not confirmed("")
    assert not confirmed("yes")
    assert set(CONFIRM_WORDS) == set(i18n.LANGS)


async def test_new_token_for_another_instance_asks_and_no_keeps_everything(
    cabin: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cabin_url = cabin
    h = Harness(monkeypatch, HAConnection("http://home:8123", "old", "stored"))
    async with await h.client() as client:
        asked = await client.post("/admin/setup", data={"url": cabin_url, "token": VALID_TOKEN})
        assert asked.status_code == 409
        assert "This is another Home Assistant instance" in asked.text
        assert "<bdi>Cabin</bdi>" in asked.text
        assert "<bdi>Home</bdi>" in asked.text
        assert VALID_TOKEN not in asked.text  # sealed, not shown
        assert h.saved == []
        pending = _pending(asked.text)
        kept = await client.post("/admin/instance/reset", data={"step": "keep", "pending": pending})
        assert kept.status_code == 200
        assert "Nothing changed" in kept.text
    assert h.saved == []
    assert h.wiped == 0
    assert h.store.bound is not None
    assert h.store.bound["location_name"] == "Home"
    record = h.audit.records[-1]
    assert (record.tool, record.decision) == ("admin:instance_reset", "denied")
    # The question was only offered: no conflict for the ingest's banner.
    assert h.store.conflicts == []


async def test_yes_backup_word_then_reset_to_the_new_instance(
    cabin: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cabin_url = cabin
    h = Harness(monkeypatch, HAConnection("http://home:8123", "old", "stored"))
    async with await h.client() as client:
        asked = await client.post("/admin/setup", data={"url": cabin_url, "token": VALID_TOKEN})
        pending = _pending(asked.text)
        backup = await client.post(
            "/admin/instance/reset", data={"step": "backup", "pending": pending}
        )
        assert "Back up the current data first?" in backup.text
        assert "value=exported disabled" in backup.text  # export comes with ADR 093
        assert "docs/setup/backup.md" in backup.text
        no_choice = await client.post(
            "/admin/instance/reset", data={"step": "final", "pending": pending}
        )
        assert no_choice.status_code == 400
        final = await client.post(
            "/admin/instance/reset", data={"step": "final", "pending": pending, "backup": "none"}
        )
        assert "To confirm, type" in final.text
        assert "<b>DELETE</b>" in final.text
        wrong = await client.post(
            "/admin/instance/reset",
            data={"step": "run", "pending": pending, "backup": "none", "word": "yes"},
        )
        assert wrong.status_code == 400
        assert "The word does not match." in wrong.text
        assert h.wiped == 0
        run = await client.post(
            "/admin/instance/reset",
            data={"step": "run", "pending": pending, "backup": "none", "word": "delete"},
        )
        assert run.status_code == 303
        assert run.headers["location"].endswith("/admin/instance")
        assert h.admin.reset.task is not None
        await h.admin.reset.task
        assert h.wiped == 1
        assert [s["url"] for s in h.saved] == [cabin_url]
        assert h.store.bound is not None
        assert h.store.bound["location_name"] == "Cabin"
        assert h.store.bound["origin"] == "reset"
        reset = h.store.reset_rows[-1]
        assert (reset.outcome, reset.backup, reset.requested_by) == ("ok", "none", "alex")
        # Sessions from before the reset end: sign in with the new Home Assistant.
        after = await client.get("/admin/instance")
        assert after.status_code == 303
    steps = [r.arguments.get("step") for r in h.audit.records if r.tool == "admin:instance_reset"]
    assert steps[-3:] == ["final", "start", "done"]
    async with await h.client() as client:
        page = await client.get("/admin/instance")
        assert page.status_code == 200
        assert "Cabin" in page.text
        assert "Resets of the data" in page.text


async def test_the_same_instance_with_a_new_token_is_stored_without_a_question(
    cabin: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cabin_url = cabin
    h = Harness(monkeypatch, HAConnection(cabin_url, "old", "stored"))
    h.store.bound = None
    h.store.bind(
        Identity(fingerprint(["dev-x", "dev-gone"]), "Cabin"), cabin_url, "connect", "ingest"
    )
    async with await h.client() as client:
        done = await client.post("/admin/setup", data={"url": cabin_url, "token": VALID_TOKEN})
    assert done.status_code == 200, done.text
    assert len(h.saved) == 1
    assert h.wiped == 0


async def test_conflict_seen_by_the_ingest_shows_a_banner(
    cabin: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cabin_url = cabin
    # The connection (e.g. XOMTRA_HA_URL) now points to another instance.
    h = Harness(monkeypatch, HAConnection(cabin_url, VALID_TOKEN, "env"))
    assert h.store.bound is not None
    h.store.conflict(h.store.bound["id"], Identity(frozenset(), "Cabin"), cabin_url, "ingest")
    async with await h.client() as client:
        overview = await client.get("/admin/")
        assert "Another Home Assistant instance answers at the connection." in overview.text
        page = await client.get("/admin/instance")
        assert "Start over with the new instance" in page.text
        ask = await client.post("/admin/instance/reset", data={"step": "ask"})
        assert ask.status_code == 200
        assert "nothing changes: xomtra keeps the data" in ask.text
        assert "name=pending" not in ask.text


async def test_a_refused_account_is_named_not_an_unreachable_home_assistant(
    cabin: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 126 D: an administrator's token at the reset and, promoted after the check of
    the connection, in the setup; both say why and what to do."""
    fake, cabin_url = cabin
    admin = {"id": "x", "name": "xomtra", "is_admin": True, "is_owner": False}
    accounts = iter([{**admin, "is_admin": False}])
    fake.handlers["auth/current_user"] = lambda _msg: next(accounts, admin)
    h = Harness(monkeypatch, HAConnection(cabin_url, VALID_TOKEN, "stored"))
    async with await h.client() as client:
        setup = await client.post("/admin/setup", data={"url": cabin_url, "token": VALID_TOKEN})
        record = h.audit.records[-1]
        assert (record.tool, record.decision) == ("admin:setup", "denied")
        reset = await client.post("/admin/instance/reset", data={"step": "ask"})
        record = h.audit.records[-1]
        assert (record.tool, record.decision) == ("admin:instance_reset", "denied")
        assert record.outcome == "denied"
        fake.handlers["auth/current_user"] = lambda _msg: None
        unclear = await client.post("/admin/instance/reset", data={"step": "ask"})
        assert (h.audit.records[-1].tool, h.audit.records[-1].outcome) == (
            "admin:instance_reset",
            "error",
        )
        assert VALID_TOKEN not in repr(h.audit.records)
    for resp in (setup, reset):
        assert resp.status_code == 502
        assert "belongs to an administrator of Home Assistant" in resp.text
        assert "create a user without administrator rights" in resp.text
        assert "Try again" not in resp.text
    assert "Nothing changed." in reset.text
    assert "Home Assistant did not say" in unclear.text
    assert (h.saved, h.wiped) == ([], 0)


async def test_setup_code_may_answer_for_copied_data(
    cabin: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Data copied from another installation, no connection stored yet: the setup code.
    _, cabin_url = cabin
    h = Harness(monkeypatch, None)
    code = h.codes.issue(bootstrap.SETUP)
    async with await h.client(signed_in=False) as client:
        asked = await client.post(
            "/admin/setup", data={"code": code, "url": cabin_url, "token": VALID_TOKEN}
        )
        assert asked.status_code == 409
        pending = _pending(asked.text)
        refused = await client.post(
            "/admin/instance/reset", data={"step": "backup", "pending": pending}
        )
        assert refused.status_code == 303  # no code: sign in
        backup = await client.post(
            "/admin/instance/reset", data={"step": "backup", "pending": pending, "code": code}
        )
        assert backup.status_code == 200
        assert f"name=code value='{code}'" in backup.text


async def test_expired_or_forged_question_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch, HAConnection("http://home:8123", "old", "stored"))
    async with await h.client() as client:
        resp = await client.post(
            "/admin/instance/reset", data={"step": "run", "pending": "forged", "word": "DELETE"}
        )
    assert resp.status_code == 400
    assert "expired" in resp.text
    assert h.wiped == 0


def test_steps_are_translated() -> None:
    store = MemoryAdminInstanceStore()
    flow = ResetFlow(store, MemoryAuditSink().write, wipe=dict)
    store.bind(HOME, None, "connect", "ingest")
    state = store.state()
    target = Target(Identity(frozenset(), "Cabin"), "http://cabin:8123")
    tag = re.compile(r"(<[^>]*>)")
    for lang in ("cs", "de", "pl", "nl"):
        html = (
            flow.ask(state, target, from_setup=True)
            + flow.ask(state, target, from_setup=False)
            + flow.backup(target)
            + flow.final(target, "none", lang, "The word does not match.")
        )
        before = {p.strip() for p in tag.split(html)[::2]}
        after = {p.strip() for p in tag.split(i18n.translate(html, lang))[::2]}
        allowed = {"", "(", "Cabin", "Home", "http://cabin:8123", CONFIRM_WORDS[lang]}
        left = {p for p in before & after if p not in allowed and not p.startswith("0000")}
        assert not left, (lang, left)
