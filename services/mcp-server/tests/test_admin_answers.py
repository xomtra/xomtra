import json
from typing import Any

import httpx2

from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.answer_sets import MemoryAnswerSetStore
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.guidelines import SETS_MAX, TEXT_MAX

BASE = "https://xomtra.lan"
ORIGIN = {"origin": BASE}
BASIC = "## Basic rules\n- Use only values you fetched from xomtra."


def seeded() -> MemoryAnswerSetStore:
    """The start profiles as migration 0016 creates them (ADR 131), Default active."""
    store = MemoryAnswerSetStore()
    store.seed("profile:default", "Default", f"{BASIC}\n\nAnswer first.", origin="default")
    store.seed("profile:concise", "Concise", f"{BASIC}\n\nShort.", origin="concise")
    store.seed("profile:basic", "Basic rules", BASIC, origin="basic")
    store.activate("profile:default", "xomtra:install")
    return store


def client_for(store: MemoryAnswerSetStore, audit: MemoryAuditSink) -> httpx2.AsyncClient:
    app = AdminApp(
        AdminSettings(auth_mode="none", base_url=BASE), data=None, audit=audit, answer_sets=store
    ).build()
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


async def post(client: httpx2.AsyncClient, **data: str) -> Any:
    return await client.post("/admin/answers", data=data, headers=ORIGIN)


async def test_start_profiles_are_editable_and_activation() -> None:
    store, audit = seeded(), MemoryAuditSink()
    async with client_for(store, audit) as client:
        page = await client.get("/admin/answers")
        assert page.status_code == 200
        for name in ("Default", "Concise", "Basic rules"):
            assert f"<bdi>{name}</bdi>" in page.text
        assert "cannot be changed" not in page.text
        assert "Answer first" in page.text  # the active profile is shown
        assert "start set" in page.text

        done = await post(client, action="activate", set="profile:basic")
        assert done.status_code == 303
        assert store.active_set().id == "profile:basic"  # type: ignore[union-attr]
        assert (await post(client, action="activate", set="factory:default")).status_code == 400
        # A start profile is edited like any other (ADR 131), with history.
        saved = await post(
            client, action="save", set="profile:default", name="Default", text="Be brief."
        )
        assert saved.status_code == 303
        assert store.get("profile:default").set.text == "Be brief."  # type: ignore[union-attr]
        assert store.get("profile:default").set.origin == "default"  # type: ignore[union-attr]
        page = await client.get("/admin/answers?set=profile:default")
        assert "no basic rules" in page.text
        # ... and deleted like any other, unless it is active.
        gone = await post(client, action="delete", set="profile:default", confirm="1")
        assert gone.status_code == 303
        assert store.get("profile:default") is None
    assert any(r.tool == "admin:answers_activate" for r in audit.records)


async def test_no_active_profile_is_shown_as_such() -> None:
    store, audit = MemoryAnswerSetStore(), MemoryAuditSink()
    store.create("Moje", "", "Text.", by="admin")
    async with client_for(store, audit) as client:
        page = await client.get("/admin/answers")
    assert page.status_code == 200
    assert "No set is active" in page.text
    assert store.active_set() is None


async def test_upgrade_marks_and_dismissing_the_notice() -> None:
    store, audit = seeded(), MemoryAuditSink()
    store.seed(
        "custom:a", "Moje", f"{BASIC}\n\nMine.", by="xomtra:upgrade", upgrade_notice="Basic rules"
    )
    store.seed("custom:b", "Big", "x" * 7500, by="admin", needs_review=True)
    async with client_for(store, audit) as client:
        page = await client.get("/admin/answers?set=custom:a")
        assert "extended by update" in page.text
        assert "A new release of xomtra added the section" in page.text
        assert "xomtra:upgrade" not in page.text  # a reserved author is shown as xomtra
        hidden = await post(client, action="dismiss", set="custom:a")
        assert hidden.status_code == 303
        assert store.get("custom:a").upgrade_notice is None  # type: ignore[union-attr]
        big = await client.get("/admin/answers?set=custom:b")
        assert "could not add a section" in big.text
        await post(client, action="save", set="custom:b", name="Big", text="Short now.")
        assert store.get("custom:b").needs_review is False  # type: ignore[union-attr]


async def test_duplicate_edit_preview_restore_delete() -> None:
    store, audit = seeded(), MemoryAuditSink()
    async with client_for(store, audit) as client:
        dup = await post(client, action="duplicate", set="profile:default", name="Moje")
        assert dup.status_code == 303
        mine = next(s for s in store.profiles() if s.set.name == "Moje")
        assert mine.set.origin is None  # a copy is not a start profile
        assert "Answer first" in mine.set.text

        text = "Answer in Czech.\r\n\r\n\r\n<script>alert(1)</script>  "
        saved = await post(client, action="save", set=mine.set.id, name="Moje", text=text)
        assert saved.status_code == 303
        stored = store.get(mine.set.id)
        assert stored is not None
        assert stored.set.text == "Answer in Czech.\n\n<script>alert(1)</script>"
        page = await client.get(f"/admin/answers?set={mine.set.id}")
        assert "<script>alert(1)</script>" not in page.text
        assert "&lt;script&gt;" in page.text
        assert "History of this set" in page.text

        preview = await post(client, action="preview", set=mine.set.id, name="Moje", text="Hi")
        assert preview.status_code == 200
        assert "Answer guidelines set &quot;Moje&quot;" in preview.text
        assert "Core rules" not in preview.text  # nothing is added (ADR 131)
        empty = await post(client, action="preview", set=mine.set.id, name="Moje", text="")
        assert "the assistant gets no guidelines" in empty.text
        assert store.get(mine.set.id).set.text.startswith("Answer in Czech")  # type: ignore[union-attr]

        too_long = await post(
            client, action="save", set=mine.set.id, name="Moje", text="x" * (TEXT_MAX + 1)
        )
        assert too_long.status_code == 400
        assert "at most" in too_long.text
        clash = await post(client, action="save", set=mine.set.id, name="default", text="x")
        assert clash.status_code == 400

        first = store.versions(mine.set.id)[-1]
        restored = await post(client, action="restore", set=mine.set.id, version=str(first.id))
        assert restored.status_code == 303
        assert "Answer first" in store.get(mine.set.id).set.text  # type: ignore[union-attr]

        await post(client, action="activate", set=mine.set.id)
        active = await post(client, action="delete", set=mine.set.id, confirm="1")
        assert active.status_code == 400
        await post(client, action="activate", set="profile:default")
        gone = await post(client, action="delete", set=mine.set.id, confirm="1")
        assert gone.status_code == 303
        assert store.get(mine.set.id) is None


async def test_export_import_and_limits() -> None:
    store, audit = seeded(), MemoryAuditSink()
    store.create("Moje", "popis", "Text sady.", by="admin")
    async with client_for(store, audit) as client:
        export = await client.get("/admin/answers/export")
        assert export.status_code == 200
        data = export.json()
        assert data["xomtra_answer_sets"] == 1
        assert {"name": "Moje", "description": "popis", "text": "Text sady."} in data["sets"]
        assert len(data["sets"]) == 4  # the start profiles too
        assert data["active"] == "Default"

        mine = {**data, "sets": [s for s in data["sets"] if s["name"] == "Moje"]}
        imported = await post(client, action="import", json=json.dumps(mine))
        assert imported.status_code == 303
        names = sorted(s.set.name for s in store.profiles())
        assert names == ["Basic rules", "Concise", "Default", "Moje", "Moje (2)"]
        bad = await post(client, action="import", json="[1]")
        assert bad.status_code == 400

        for i in range(SETS_MAX - 5):
            store.create(f"s{i}", "", "", by="admin")
        full = await post(client, action="create", name="one more")
        assert full.status_code == 400


async def test_user_text_is_not_translated() -> None:
    store, audit = seeded(), MemoryAuditSink()
    set_id = store.create("Overview", "", "Overview", by="admin")
    async with client_for(store, audit) as client:
        page = await client.get(
            f"/admin/answers?set={set_id}", headers={"cookie": "xomtra_lang=cs"}
        )
    assert "<bdi>Overview</bdi>" in page.text
    assert ">Overview</textarea>" in page.text
    assert "<bdi>Default</bdi>" in page.text  # start profile names are user text now
    assert "Styl a pravidla odpovědí" in page.text
    assert "Asistent dostane přesně tento text" in page.text
