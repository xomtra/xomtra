"""The admin menu (HLD kap. 12): eight items with tabs, other roles see only their tokens."""

import re
from typing import Any

import httpx2
from pydantic import SecretStr

from xomtra_mcp.access import READER, MemoryAccessStore
from xomtra_mcp.admin import html, i18n, view
from xomtra_mcp.admin.analysis import MemorySettingsStore
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.tokens import MemoryTokenStore

BASE = "https://xomtra.lan"

ADMIN_MENU = [
    "Overview",
    "Home Assistant",
    "Users",
    "MCP roles",
    "AI assistants",
    "MCP Guardrails",
    "Data",
    "Audit log",
]


def _render(title: str, **kwargs: object) -> str:
    kwargs.setdefault("admin", True)  # the route wrapper sets it from the role
    token = view.current.set(view.View(**kwargs))  # type: ignore[arg-type]
    try:
        return html.page(title, "<p>body</p>", "jana")
    finally:
        view.current.reset(token)


def _menu(page: str) -> list[str]:
    header = page.split("<header>", 1)[1].split("</header>", 1)[0]
    return re.findall(r"<a href=\"[^\"]*\"[^>]*>([^<]+)</a>", header.split("<nav>", 1)[1])


def _tabs(page: str) -> list[str]:
    if '<nav class="tabs">' not in page:
        return []
    bar = page.split('<nav class="tabs">', 1)[1].split("</nav>", 1)[0]
    return re.findall(r">([^<]+)</a>", bar)


def test_admin_sees_eight_items_in_setup_order() -> None:
    assert _menu(_render("Overview", access=True)) == ADMIN_MENU


def test_add_on_has_no_users_item() -> None:
    """Behind Ingress only HA admins open the panel; the item is not drawn at all."""
    menu = _menu(_render("Overview", access=False))
    assert menu == [m for m in ADMIN_MENU if m != "Users"]
    assert "/access" not in _render("Overview", access=False)


def test_other_roles_see_only_their_tokens() -> None:
    """Same links as before the reorganisation: only /tokens, in Docker and add-on."""
    for access in (True, False):
        page = _render("AI assistants", admin=False, access=access)
        assert _menu(page) == ["My assistants"]
        assert _tabs(page) == []
        links = set(re.findall(r'href="/admin(/[a-z]*)"', page))
        assert links == {"/", "/tokens"}  # the brand link; "/" sends them to /tokens
        for _, tabs in html.SECTIONS:
            for path, _, _ in tabs:
                if path not in ("/", "/tokens"):
                    assert f'href="/admin{path}"' not in page


def test_data_pages_are_tabs_of_one_item() -> None:
    page = _render("Entity changes")
    assert "<h1>Data</h1>" in page
    assert _tabs(page) == ["Catalog", "Entity changes", "Retention", "Analysis parameters"]
    assert '<a href="/admin/drift" aria-current=page>Entity changes</a>' in page
    assert '<a href="/admin/catalog" aria-current=page>Data</a>' in page
    assert "<title>Entity changes · Data · xomtra admin</title>" in page


def test_single_page_items_have_no_tabs() -> None:
    page = _render("MCP Guardrails")
    assert "<h1>MCP Guardrails</h1>" in page
    assert _tabs(page) == []
    instance = _render("HA instance")
    assert "<h1>Home Assistant</h1>" in instance
    assert "<title>HA instance · Home Assistant · xomtra admin</title>" in instance


def test_menu_is_translated() -> None:
    page = _render("Retention", lang="cs", access=True)
    assert _menu(page) == [
        "Přehled",
        "Home Assistant",
        "Uživatelé",
        "MCP Role",
        "AI asistenti",
        "MCP Guardrails",
        "Data",
        "Audit Log",
    ]
    assert _tabs(page) == ["Katalog", "Změny entit", "Uchovávání", "Parametry Analýz"]
    assert "<title>Uchovávání · Data · xomtra admin</title>" in page


def test_data_lake_is_not_translated_as_data() -> None:
    """The short entry "Data" must not turn the heading Data Lake into "Daten Lake"."""
    token = view.current.set(view.View(lang="de", admin=True))
    try:
        page = html.page("Retention", "<h2>Data Lake</h2>", None)
    finally:
        view.current.reset(token)
    assert "<h2>Data Lake</h2>" in page
    assert "<h1>Daten</h1>" in page


def test_every_page_title_belongs_to_one_item() -> None:
    titles = [t[1] for _, tabs in html.SECTIONS for t in tabs]
    assert len(titles) == len(set(titles))


# ---- findings on the overview (menu PR 2) ---------------------------------------------


def _session_app(access_mode: str = "local") -> tuple[Any, Any]:
    settings = AdminSettings(
        auth_mode="ha",
        access_mode=access_mode,  # type: ignore[arg-type]
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("m" * 40),
    )
    access = MemoryAccessStore()
    access.ha_user_seen("u-admin", "u-admin", True)
    access.ha_user_seen("u-reader", "u-reader", False)
    access.set_ha_user_role("u-reader", READER, "test")
    admin = AdminApp(
        settings,
        data=None,
        audit=MemoryAuditSink(),
        tokens=MemoryTokenStore(),
        access=access,
        analysis=MemorySettingsStore(),
    )
    return admin, admin.build()


async def _client(admin: Any, app: Any, user_id: str) -> httpx2.AsyncClient:
    cookie = await admin.start_session({"idp": "ha", "sub": user_id, "username": user_id})
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url=BASE,
        cookies={SESSION_COOKIE: cookie},
    )


async def test_findings_redirect_to_the_overview_for_admins() -> None:
    admin, app = _session_app()
    async with await _client(admin, app, "u-admin") as client:
        old = await client.get(f"{PREFIX}/findings?type=anomaly")
        overview = await client.get(f"{PREFIX}/")
    assert old.status_code == 301
    assert old.headers["location"] == f"{PREFIX}/?type=anomaly"
    assert "<h2>Current findings</h2>" in overview.text
    assert "<details><summary>Dismissed</summary>" in overview.text


async def test_reader_gets_no_findings_and_no_redirect() -> None:
    """The redirect sits behind the role check: a Reader learns nothing about it."""
    admin, app = _session_app()
    async with await _client(admin, app, "u-reader") as client:
        old = await client.get(f"{PREFIX}/findings")
        overview = await client.get(f"{PREFIX}/")
        dismiss = await client.post(
            f"{PREFIX}/findings/dismiss",
            data={"type": "anomaly", "entity": "sensor.a", "days": "30"},
            headers={"sec-fetch-site": "same-origin", "origin": BASE},
        )
    assert old.status_code == 403
    assert "location" not in old.headers
    assert "Current findings" not in old.text
    assert overview.status_code == 303
    assert overview.headers["location"].endswith("/tokens")
    assert "Current findings" not in overview.text
    assert dismiss.status_code == 403
    assert "Your role may not open this page" in dismiss.text  # the role, not the origin check


# ---- Home Assistant > Connection (menu PR 3) ------------------------------------------


async def test_home_assistant_has_connection_and_instance_tabs() -> None:
    admin, app = _session_app()
    async with await _client(admin, app, "u-admin") as client:
        ha = await client.get(f"{PREFIX}/ha")
        overview = await client.get(f"{PREFIX}/")
    assert ha.status_code == 200
    assert "<h1>Home Assistant</h1>" in ha.text
    assert _tabs(ha.text) == ["Connection", "Instance"]
    assert "Entities in HA" in ha.text
    # The overview no longer carries the connection settings.
    assert "Entities in HA" not in overview.text
    assert "/setup" not in overview.text


async def test_reader_cannot_open_home_assistant() -> None:
    admin, app = _session_app()
    async with await _client(admin, app, "u-reader") as client:
        ha = await client.get(f"{PREFIX}/ha")
    assert ha.status_code == 403
    assert "Entities in HA" not in ha.text


# ---- Users and MCP tokens (menu PR 4) -------------------------------------------------


async def test_access_moves_to_users_for_admins_only() -> None:
    admin, app = _session_app()
    async with await _client(admin, app, "u-admin") as client:
        old = await client.get(f"{PREFIX}/access")
        users = await client.get(f"{PREFIX}/users")
    assert old.status_code == 301
    assert old.headers["location"] == f"{PREFIX}/users"
    assert users.status_code == 200
    assert "<h1>Users</h1>" in users.text
    assert "u-reader" in users.text


async def test_reader_gets_neither_users_nor_the_redirect() -> None:
    admin, app = _session_app()
    async with await _client(admin, app, "u-reader") as client:
        old = await client.get(f"{PREFIX}/access")
        users = await client.get(f"{PREFIX}/users")
        tokens = await client.get(f"{PREFIX}/tokens")
        role = await client.post(
            f"{PREFIX}/access/role",
            data={"id": "u-reader", "role": ""},
            headers={"sec-fetch-site": "same-origin", "origin": BASE},
        )
    for resp in (old, users):
        assert resp.status_code == 403
        assert "location" not in resp.headers
        assert "u-admin" not in resp.text
    assert role.status_code == 403
    assert "Your role may not open this page" in role.text
    assert tokens.status_code == 200
    assert "<form id=issue" in tokens.text
    # Their tokens page has no role choice and no link to the users or roles.
    assert "name=role value=xomtra.Admin" not in tokens.text
    assert f'href="{PREFIX}/users"' not in tokens.text
    assert f"href='{PREFIX}/roles/xomtra.Reader'" not in tokens.text


async def test_claude_connectors_only_for_admins() -> None:
    """Public mode: the connector sign-ins are on MCP tokens, for admins only."""
    admin, app = _session_app("public")
    async with await _client(admin, app, "u-admin") as client:
        mine = await client.get(f"{PREFIX}/tokens")
    async with await _client(admin, app, "u-reader") as client:
        theirs = await client.get(f"{PREFIX}/tokens?via=lan")
    assert mine.status_code == 200
    assert "<h2>Connected assistants</h2>" in mine.text
    assert theirs.status_code == 200
    assert "also works from the internet" in theirs.text
    assert "<h2>Connected assistants</h2>" not in theirs.text
    assert "/access/disconnect" not in theirs.text


# ---- My token (menu PR 5) -------------------------------------------------------------


def test_other_roles_see_my_token() -> None:
    for access in (True, False):
        page = _render("AI assistants", admin=False, access=access)
        assert _menu(page) == ["My assistants"]
        assert "<h1>My assistants</h1>" in page
        assert "<title>My assistants · xomtra admin</title>" in page
    admin = _render("AI assistants")
    assert "<h1>AI assistants</h1>" in admin
    assert "My assistants" not in admin


async def test_reader_my_token_page_is_short_and_own_only() -> None:
    admin, app = _session_app()
    async with await _client(admin, app, "u-admin") as client:
        issued = await client.post(
            f"{PREFIX}/tokens/issue",
            data={"description": "admin laptop", "role": "xomtra.Reader", "days": "30"},
            headers={"sec-fetch-site": "same-origin", "origin": BASE},
        )
    assert issued.status_code == 200
    async with await _client(admin, app, "u-reader") as client:
        own = await client.post(
            f"{PREFIX}/tokens/issue",
            data={"description": "reader phone", "role": "xomtra.Admin", "days": "30"},
            headers={"sec-fetch-site": "same-origin", "origin": BASE},
        )
        page = await client.get(f"{PREFIX}/tokens")
    assert own.status_code == 200
    assert "reader phone" in page.text  # their own token is listed
    assert "xomtra.Admin" not in page.text  # the asked Admin role was not given
    stored = [t for t in admin.tokens.list() if t.description == "reader phone"]
    assert [t.role for t in stored] == ["xomtra.Reader"]
    assert page.status_code == 200
    assert "<h1>My assistants</h1>" in page.text
    assert "admin laptop" not in page.text  # not the tokens of others
    assert "name=role value=xomtra.Admin" not in page.text
    # Every href, whatever its quotes; only the static files besides the two pages.
    hrefs = re.findall(r"""href=["']?([^"'\s>]+)""", page.text)
    pages = {h.split("?")[0] for h in hrefs if h.startswith(PREFIX)}
    assert pages - {f"{PREFIX}/static.css", f"{PREFIX}/favicon.svg"} <= {
        f"{PREFIX}/",
        f"{PREFIX}/tokens",
    }


# ---- MCP roles (menu PR 6) ------------------------------------------------------------


async def test_mcp_roles_list_and_reader_tab() -> None:
    admin, app = _session_app()
    async with await _client(admin, app, "u-admin") as client:
        roles = await client.get(f"{PREFIX}/roles")
        old = await client.get(f"{PREFIX}/reader")
    assert roles.status_code == 200
    assert "<h1>MCP roles</h1>" in roles.text
    assert _tabs(roles.text) == ["Roles", "xomtra.Reader"]
    assert "xomtra.Admin" in roles.text
    assert f"href='{PREFIX}/roles/xomtra.Reader'" in roles.text
    assert old.status_code == 301
    assert old.headers["location"] == f"{PREFIX}/roles/xomtra.Reader"
    async with await _client(admin, app, "u-admin") as client:
        await client.get(f"{PREFIX}/roles/xomtra.Reader")
    tools = [r.tool for r in admin.audit.records]
    # The editor keeps the audit name of the former page; the old address has its own.
    assert tools[-3:] == ["admin:roles", "admin:reader_redirect", "admin:reader"]


async def test_reader_gets_no_roles_and_no_redirect() -> None:
    admin, app = _session_app()
    async with await _client(admin, app, "u-reader") as client:
        for path in ("/roles", "/roles/xomtra.Reader", "/reader"):
            resp = await client.get(f"{PREFIX}{path}")
            assert resp.status_code == 403, path
            assert "location" not in resp.headers
            assert "hidden domains" not in resp.text


def test_entra_token_note_has_no_local_access_pointer() -> None:
    """With Entra ID the MCP tokens note does not point to docs/setup/local-access.md."""
    entra = AdminSettings(
        auth_mode="entra",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        entra_tenant_id="00000000-0000-0000-0000-000000000001",
        entra_client_id="00000000-0000-0000-0000-000000000002",
        entra_client_secret=SecretStr("secret"),
        admin_session_key=SecretStr("m" * 40),
    )
    ha, _ = _session_app("public")
    for admin, pointer in (
        (AdminApp(entra, data=None, audit=MemoryAuditSink()), False),
        (ha, True),
    ):
        note = admin._local_only_note()
        assert ("local-access.md" in note) is pointer
        assert "<code>XOMTRA_ACCESS_MODE=local</code>" in note
        for lang in ("cs", "de", "pl", "nl"):
            translated = i18n.translate(note, lang)
            assert "In the public mode" not in translated
            assert "only in the local access mode" not in translated


def test_a_page_without_the_role_wrapper_is_not_an_admin_page() -> None:
    """ADR 135 review: a View nobody set from a role shows only the user's own items."""
    assert view.View().admin is False
    assert view.current.get().admin is False
    page = html.page("AI assistants", "<p>body</p>", "jana")
    assert _menu(page) == ["My assistants"]
