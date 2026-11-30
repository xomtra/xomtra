"""The admin menu (HLD kap. 12): eight items with tabs, other roles see only their tokens."""

import re

from xomtra_mcp.admin import html, view

ADMIN_MENU = [
    "Overview",
    "Home Assistant",
    "Users",
    "MCP roles",
    "MCP tokens",
    "MCP Guardrails",
    "Data",
    "Audit log",
]


def _render(title: str, **kwargs: object) -> str:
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
        page = _render("MCP tokens", admin=False, access=access)
        assert _menu(page) == ["MCP tokens"]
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
        "MCP Tokeny",
        "MCP Guardrails",
        "Data",
        "Audit Log",
    ]
    assert _tabs(page) == ["Katalog", "Změny entit", "Uchovávání", "Parametry Analýz"]
    assert "<title>Uchovávání · Data · xomtra admin</title>" in page


def test_data_lake_is_not_translated_as_data() -> None:
    """The short entry "Data" must not turn the heading Data Lake into "Daten Lake"."""
    token = view.current.set(view.View(lang="de"))
    try:
        page = html.page("Retention", "<h2>Data Lake</h2>", None)
    finally:
        view.current.reset(token)
    assert "<h2>Data Lake</h2>" in page
    assert "<h1>Daten</h1>" in page


def test_every_page_title_belongs_to_one_item() -> None:
    titles = [t[1] for _, tabs in html.SECTIONS for t in tabs]
    assert len(titles) == len(set(titles))
