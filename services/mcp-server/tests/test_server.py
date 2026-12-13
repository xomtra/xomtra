import contextlib
from collections.abc import AsyncIterator

import pytest
from fastmcp import Client
from fastmcp.server.auth.providers.azure import AzureProvider
from pydantic import SecretStr

from xomtra_mcp.config import CLAUDE_REDIRECT_URIS, Settings
from xomtra_mcp.identity import identity_from_claims
from xomtra_mcp.server import build_auth, create_server
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        yield running


def dev_settings(**kwargs: object) -> Settings:
    return Settings(auth_mode="none", host="127.0.0.1", **kwargs)  # type: ignore[arg-type]


async def test_tools_without_ha() -> None:
    async with Client(create_server(dev_settings())) as client:
        names = {t.name for t in await client.list_tools()}
        assert names == {"whoami", "server_info"}
        info = (await client.call_tool("server_info", {})).data
        assert info["home_assistant_configured"] is False
        who = (await client.call_tool("whoami", {})).data
        assert who["authenticated"] is True  # the development identity, as the policy sees it
        assert who["roles"] == ["xomtra.Admin"]


class OverviewData:
    """Stands in for the Data Lake: ha_overview reads the stored registries."""

    def ha_overview(self, _access: object) -> dict[str, object]:
        return {"floors": 0, "areas": 1, "devices": 0, "entities_by_domain": {"sensor": 1}}


async def test_ha_overview_without_ha_token(fake_ha: tuple[FakeHA, str]) -> None:
    # ADR 098: the MCP server never talks to HA with a token, even if one is set.
    fake, url = fake_ha
    settings = dev_settings(ha_url=url, ha_token=SecretStr(VALID_TOKEN))
    server = create_server(settings, data=OverviewData())  # type: ignore[arg-type]
    async with Client(server) as client:
        result = (await client.call_tool("ha_overview", {})).data
        info = (await client.call_tool("server_info", {})).data
    assert result["areas"] == 1
    assert result["entities_by_domain"] == {"sensor": 1}
    assert result["home_assistant_version"] is None
    assert info["home_assistant_configured"] is True
    assert fake.connections == []


def test_build_auth_entra() -> None:
    settings = Settings(
        auth_mode="entra",
        access_mode="public",
        base_url="https://mcp.example.org",  # type: ignore[arg-type]
        entra_tenant_id="00000000-0000-0000-0000-000000000001",
        entra_client_id="00000000-0000-0000-0000-000000000002",
        entra_client_secret=SecretStr("secret"),
        jwt_signing_key=SecretStr("k" * 48),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr("pw"),
    )
    auth = build_auth(settings)
    assert isinstance(auth, AzureProvider)
    assert auth.identifier_uri == "api://00000000-0000-0000-0000-000000000002"
    # Entra connectors are not pending yet (PR 2e): only Claude's callbacks.
    assert auth._allowed_client_redirect_uris == CLAUDE_REDIRECT_URIS


def test_identity_from_nested_claims() -> None:
    ident = identity_from_claims(
        {
            "upstream_claims": {
                "oid": "o1",
                "name": "Jane",
                "preferred_username": "jane@example.org",
                "roles": ["xomtra.Reader"],
            }
        },
        ["api://x/mcp.access"],
    )
    assert ident.subject == "o1"
    assert ident.roles == ("xomtra.Reader",)
    assert ident.username == "jane@example.org"


def test_identity_from_flat_claims() -> None:
    ident = identity_from_claims({"sub": "s1", "upn": "u@example.org"}, [])
    assert ident.subject == "s1"
    assert ident.roles == ()


def profile_store():  # type: ignore[no-untyped-def]
    from xomtra_mcp.answer_sets import MemoryAnswerSetStore

    store = MemoryAnswerSetStore()
    store.seed(
        "profile:default",
        "Default",
        "## Basic rules\n- Never invent data.\n\nAnswer first.",
        origin="default",
    )
    store.activate("profile:default", "xomtra:install")
    return store


async def test_instructions_carry_no_rules_only_the_read_only_fact() -> None:
    """ADR 131: no rules in the code; instructions say where the guidelines are."""
    text = " ".join((create_server(dev_settings()).instructions or "").split())
    assert "xomtra only reads data and cannot control the house." in text
    assert "every result with house data carries answer_guidelines" in text
    for gone in ("No jokes", "Core rules", "presence, sleep", "Answer first", "Friendly"):
        assert gone not in text, gone


async def test_guidelines_reach_the_model_without_instructions() -> None:
    """ADR 080, 131: server_info carries the active profile, its name and version."""
    from xomtra_mcp.guidelines import Guidelines

    store = profile_store()
    srv = create_server(dev_settings(), guidelines=Guidelines(store.active_set, ttl=0))
    async with Client(srv) as client:
        info = (await client.call_tool("server_info", {})).data
        tools = {t.name: t for t in await client.list_tools()}
    assert info["answer_guidelines"].startswith('Answer guidelines set "Default"')
    assert "Answer first" in info["answer_guidelines"]
    assert info["answer_guidelines_set"] == "Default"
    assert info["answer_guidelines_version"] == store.get("profile:default").set.version
    assert "guidelines" in (tools["server_info"].description or "")


async def test_active_set_is_read_for_every_call() -> None:
    """ADR 090, 131: a profile chosen in the admin GUI applies without a restart; nothing
    is added to it and without a profile there is nothing."""
    from xomtra_mcp.guidelines import Guidelines

    store = profile_store()
    srv = create_server(dev_settings(), guidelines=Guidelines(store.active_set, ttl=0))
    set_id = store.create("Haiku", "", "Answer in a haiku.", by="admin")
    store.activate(set_id, by="admin")
    async with Client(srv) as client:
        text = (await client.call_tool("server_info", {})).data["answer_guidelines"]
        assert 'set "Haiku"' in text
        assert "invent" not in text  # no core rules from the code
        store.update(set_id, "Haiku", "", "Answer in two haiku.", by="admin")
        text = (await client.call_tool("server_info", {})).data["answer_guidelines"]
        assert "two haiku" in text
        store.update(set_id, "Haiku", "", "", by="admin")
        info = (await client.call_tool("server_info", {})).data
        assert info["answer_guidelines"] == ""
        assert info["answer_guidelines_set"] is None  # ADR 131 7a
        # A deleted active profile: no guidelines, no fallback (ADR 131 7c).
        store.delete(set_id, by="admin")
        info = (await client.call_tool("server_info", {})).data
        assert info["answer_guidelines"] == ""
        assert info["answer_guidelines_set"] is None


def test_store_outage_keeps_the_last_set() -> None:
    from xomtra_mcp.guidelines import AnswerSet, Guidelines

    calls = {"n": 0}

    def source():  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("down")
        return AnswerSet("profile:concise", "Concise", "Short.")

    guidelines = Guidelines(source, ttl=0)
    assert guidelines.active().name == "Concise"  # type: ignore[union-attr]
    assert guidelines.active().name == "Concise"  # type: ignore[union-attr]
    assert calls["n"] == 2


def test_store_outage_longer_than_the_stale_limit_refuses() -> None:
    """ADR 131 7b: the last profile is served for at most STALE_MAX_SECONDS of outage;
    then data tools refuse until a read succeeds again."""
    from xomtra_mcp import guidelines as g

    up = {"db": True}

    def source():  # type: ignore[no-untyped-def]
        if not up["db"]:
            raise RuntimeError("down")
        return g.AnswerSet("profile:basic", "Basic rules", "## Basic rules\n- x")

    clock = {"t": 1000.0}
    guidelines = g.Guidelines(source, ttl=30, stale_max=600, clock=lambda: clock["t"])
    assert guidelines.active().name == "Basic rules"  # type: ignore[union-attr]
    up["db"] = False
    clock["t"] += 590
    assert guidelines.active().name == "Basic rules"  # type: ignore[union-attr]
    clock["t"] += 30
    with pytest.raises(g.GuidelinesUnavailableError):
        guidelines.active()
    assert guidelines.state == "unavailable"
    up["db"] = True
    with pytest.raises(g.GuidelinesUnavailableError):  # within RETRY_SECONDS
        guidelines.active()
    clock["t"] += g.RETRY_SECONDS
    assert guidelines.active().name == "Basic rules"  # type: ignore[union-attr]
    assert guidelines.state == "ok"


def test_the_store_is_read_without_holding_the_lock() -> None:
    """A slow store does not block calls that the cache can answer."""
    import threading

    from xomtra_mcp import guidelines as g

    entered, release = threading.Event(), threading.Event()
    clock = {"t": 1000.0}

    def source():  # type: ignore[no-untyped-def]
        if clock["t"] > 1000.0:
            entered.set()
            release.wait(5)
        return g.AnswerSet("profile:basic", "Basic rules", "## Basic rules")

    guidelines = g.Guidelines(source, ttl=30, clock=lambda: clock["t"])
    guidelines.active()
    clock["t"] += 31
    slow = threading.Thread(target=guidelines.active)
    slow.start()
    assert entered.wait(5)
    # The slow read claimed the refresh; this call gets the cache at once.
    assert guidelines.active().name == "Basic rules"  # type: ignore[union-attr]
    release.set()
    slow.join(5)


async def test_unread_profile_refuses_results_and_retries() -> None:
    """ADR 131 7b: a profile that was never read refuses results (fail-closed) and is
    read again after RETRY_SECONDS; /healthz shows it."""
    from fastmcp.exceptions import ToolError

    from xomtra_mcp import guidelines as g

    up = {"db": False}
    calls = {"n": 0}

    def source():  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if not up["db"]:
            raise RuntimeError("down")
        return g.AnswerSet("profile:basic", "Basic rules", "## Basic rules\n- x")

    clock = {"t": 1000.0}
    guidelines = g.Guidelines(source, clock=lambda: clock["t"])
    srv = create_server(dev_settings(), guidelines=guidelines)
    assert guidelines.state == "unavailable"
    async with Client(srv) as client:
        with pytest.raises(ToolError, match="Answer guidelines unavailable"):
            await client.call_tool("server_info", {})
        up["db"] = True
        with pytest.raises(ToolError):  # within RETRY_SECONDS: not asked again
            await client.call_tool("server_info", {})
        assert calls["n"] == 1
        clock["t"] += g.RETRY_SECONDS
        info = (await client.call_tool("server_info", {})).data
        assert info["answer_guidelines_set"] == "Basic rules"
    assert guidelines.available
    assert guidelines.state == "ok"


async def test_healthz_shows_the_state_of_the_answer_guidelines() -> None:
    """ADR 131 7: /healthz says ok, none (no guidelines) or unavailable (data refused)."""
    import httpx2

    from xomtra_mcp.guidelines import AnswerSet, Guidelines

    def down():  # type: ignore[no-untyped-def]
        raise RuntimeError("down")

    cases = (
        (Guidelines(None), "none"),  # no store
        (Guidelines(lambda: None), "none"),  # no active profile
        (Guidelines(lambda: AnswerSet("p", "Empty", "")), "none"),
        (Guidelines(lambda: AnswerSet("p", "Basic rules", "## Basic rules")), "ok"),
        (Guidelines(down), "unavailable"),
    )
    for guidelines, expected in cases:
        with contextlib.suppress(Exception):  # the unavailable case raises
            guidelines.active()
        app = create_server(dev_settings(), guidelines=guidelines).http_app()
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c,
        ):
            body = (await c.get("/healthz")).json()
        assert body == {"status": "ok", "answer_guidelines": expected}, expected


def test_check_set_limits_and_section() -> None:
    from xomtra_mcp.guidelines import TEXT_MAX, check_set, clean_text, has_section

    assert has_section("x\n  ## BASIC rules  \ny")
    assert not has_section("### Basic rules\n")
    assert not has_section("## Basic rules extra")

    assert check_set("Moje sada", "", "text") == []
    assert check_set("", "", "x")
    assert check_set("<b>", "", "x")
    assert check_set("ok", "", "x" * (TEXT_MAX + 1))
    assert check_set("ok", "", "a\x00b")
    assert clean_text("a  \r\n\r\n\r\n\nb ") == "a\n\nb"


# Every module that uses the guidelines module, the names it takes from it, and the test of
# the state without guidelines there (ADR 131 7a, 7c; docs/security.md, "Without answer
# guidelines"). The database side (guidance.active_profile()) is tested in hacore.
GUIDELINE_READERS = {
    "guidelines.py": (set(), "test_compose_without_a_profile_is_empty"),
    "server.py": (
        {"PROTOCOL", "Guidelines", "GuidelinesUnavailableError", "compose"},
        "test_active_set_is_read_for_every_call",
    ),
    "admin/answers.py": (
        {
            "DESCRIPTION_MAX",
            "NAME_MAX",
            "SETS_MAX",
            "TEXT_MAX",
            "AnswerSet",
            "check_set",
            "clean_text",
            "compose",
            "has_section",
        },
        "test_no_active_profile_is_shown_as_such",
    ),
    "answer_sets.py": (
        {"AnswerSet"},
        "test_upgrade_maps_core_only_and_a_deleted_profile_gives_nothing",
    ),
}


def test_compose_without_a_profile_is_empty() -> None:
    from xomtra_mcp.guidelines import AnswerSet, compose

    assert compose(None) == ""
    assert compose(AnswerSet("p", "Empty", " \n ")) == ""
    assert compose(AnswerSet("p", "Basic rules", "## Basic rules")).startswith(
        'Answer guidelines set "Basic rules"'
    )


def _guideline_imports(tree: object) -> set[str] | None:
    """Names a module takes from xomtra_mcp.guidelines; None if it does not use it."""
    import ast

    names: set[str] = set()
    used = False
    for node in ast.walk(tree):  # type: ignore[arg-type]
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.endswith("guidelines") or any(a.name == "guidelines" for a in node.names):
                used = True
                names |= {a.name for a in node.names if a.name != "guidelines"}
                if any(a.name == "guidelines" for a in node.names):
                    names.add("*module*")
        elif isinstance(node, ast.Import) and any(
            a.name.endswith(".guidelines") for a in node.names
        ):
            used = True
            names.add("*module*")
    return names if used else None


def test_the_places_that_read_the_guidelines_are_pinned() -> None:
    """Any module that imports from the guidelines module, under any name, must be in
    GUIDELINE_READERS with the names it takes, in docs/security.md and have a test of the
    state without guidelines; the review checks the list (ADR 131 7a)."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src" / "xomtra_mcp"
    found = {}
    for path in src.rglob("*.py"):
        name = path.relative_to(src).as_posix()
        imports = _guideline_imports(ast.parse(path.read_text(encoding="utf-8")))
        if name == "guidelines.py":
            imports = set()
        if imports is not None:
            found[name] = imports
    assert set(found) == set(GUIDELINE_READERS)
    for name, (names, _) in GUIDELINE_READERS.items():
        if names is not None:
            assert found[name] == names, name
    # Nothing outside these modules holds the Guidelines object under another name.
    for path in src.rglob("*.py"):
        name = path.relative_to(src).as_posix()
        if name not in GUIDELINE_READERS:
            assert "Guidelines" not in path.read_text(encoding="utf-8"), name
    root = Path(__file__).resolve().parents[3]
    doc = (root / "docs" / "security.md").read_text("utf-8")
    for name, (_, test) in GUIDELINE_READERS.items():
        assert f"`{name}`" in doc, name
        assert f"`{test}`" in doc, test


def test_without_an_audit_database_sign_in_refuses_and_development_does_not() -> None:
    """N319-1: with sign-in on and no audit database the data tools refuse; only the
    development mode without sign-in runs without guidelines."""
    from types import SimpleNamespace

    from xomtra_mcp import guidelines as g
    from xomtra_mcp.server import build_guidelines

    for mode in ("ha", "entra"):
        built = build_guidelines(SimpleNamespace(audit_dsn=None, auth_mode=mode))  # type: ignore[arg-type]
        with pytest.raises(g.GuidelinesUnavailableError):
            built.active()
        assert built.state == "unavailable"
    dev = build_guidelines(SimpleNamespace(audit_dsn=None, auth_mode="none"))  # type: ignore[arg-type]
    assert dev.active() is None
    assert dev.state == "none"


def test_a_crlf_heading_counts_as_the_section() -> None:
    from xomtra_mcp.guidelines import has_section

    assert has_section("Intro.\r\n## Basic Rules \r\nMine.")
    assert not has_section("Intro.\r\n### Basic rules\r\n")


def test_the_start_profiles_pass_the_limits_of_the_page() -> None:
    """The texts of docs/answer-profiles.md (kept equal to migrations 0016 and 0017 by a
    hacore test) can be saved unchanged on the admin page, also with the section Voice
    answers that 0017 adds at the end (ADR 133)."""
    import re
    from pathlib import Path

    from xomtra_mcp.guidelines import check_set

    doc = (Path(__file__).resolve().parents[3] / "docs" / "answer-profiles.md").read_text("utf-8")
    profiles = re.findall(r"^## (.+?)\n.*?```text\n(.*?)```", doc, re.MULTILINE | re.DOTALL)
    *profiles, (later, voice) = profiles
    assert later == "Sections added by later releases"
    assert voice.startswith("## Voice answers\n")
    assert [name for name, _ in profiles] == ["Default", "Concise", "Basic rules"]
    for name, text in profiles:
        assert check_set(name, "", text.strip()) == [], name
        assert check_set(name, "", f"{text.strip()}\n\n{voice.strip()}") == [], name
