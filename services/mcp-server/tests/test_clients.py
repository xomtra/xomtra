"""OAuth clients of connectors (ADR 126 E; RM-043 PR 4a-2): registration rules,
callbacks bound to their registration, no synthetic client, no CIMD, the consent page
names the callback hosts."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastmcp.server.auth.cimd import CIMDClientManager, CIMDDocument
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.oauth_proxy.models import ProxyDCRClient
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyUrl

from xomtra_mcp.audit import AuditError, AuditRecord, MemoryAuditSink
from xomtra_mcp.clients import MAX_CALLBACKS, callback_hosts, callback_refused
from xomtra_mcp.config import Settings
from xomtra_mcp.ha_auth import HomeAssistantProvider, RoleMap

BASE = "https://xomtra.example.com"
CLAUDE = ["https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"]


class FailingAudit(MemoryAuditSink):
    async def write(self, record: AuditRecord) -> None:
        raise AuditError("down")


def _provider(audit: Any = "memory", allowed: list[str] | None = None) -> HomeAssistantProvider:
    return HomeAssistantProvider(
        base_url=BASE,
        ha_url="http://ha.invalid",
        ha_auth_url="http://ha.invalid",
        jwt_signing_key="k" * 40,
        role_map=RoleMap(),
        allowed_client_redirect_uris=allowed,
        audit=MemoryAuditSink() if audit == "memory" else audit,
    )


def _client(client_id: str, uris: list[str], name: str | None = "Some App") -> Any:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyUrl(u) for u in uris],
        client_name=name,
        token_endpoint_auth_method="none",
    )


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "https://grok.com/cb?x=1",
        "http://127.0.0.1:33418/callback",
        "http://[::1]/cb",
    ],
)
def test_callbacks_that_register(uri: str) -> None:
    assert callback_refused(uri) is None


@pytest.mark.parametrize(
    "uri",
    [
        "http://claude.ai/cb",
        "http://localhost:3000/cb",
        "myapp://cb",
        "https://user@claude.ai/cb",
        "https://claude.ai/cb#frag",
        "https://*.claude.ai/cb",
        "https://claude.ai/*",
        "https://claude.ai/" + "a" * 2000,
        "javascript:alert(1)",
    ],
)
def test_callbacks_that_never_register(uri: str) -> None:
    assert callback_refused(uri) is not None


async def test_registration_rules_e11() -> None:
    provider = _provider()
    for uris in ([], ["http://claude.ai/cb"], ["https://claude.ai/cb#x"]):
        with pytest.raises(RegistrationError):
            await provider.register_client(_client("c-bad", uris))
    many = [f"https://claude.ai/cb{i}" for i in range(MAX_CALLBACKS + 1)]
    with pytest.raises(RegistrationError, match="At most"):
        await provider.register_client(_client("c-many", many))
    assert await provider.get_client("c-bad") is None
    assert await provider.get_client("c-many") is None


async def test_the_consent_page_names_the_hosts_and_the_audit_keeps_the_name_e12() -> None:
    audit = MemoryAuditSink()
    provider = _provider(audit)
    name = "<b>Totally Claude</b>"
    await provider.register_client(_client("c-1", CLAUDE, name))
    client = await provider.get_client("c-1")
    assert client is not None
    assert client.client_name == "claude.ai, claude.com"
    (record,) = audit.records
    assert record.tool == "connector:register"
    assert record.arguments["client_name"] == name
    assert record.arguments["callbacks"] == CLAUDE
    assert callback_hosts(["http://127.0.0.1:1/cb", "https://a.example/x"]) == (
        "loopback, a.example"
    )


async def test_no_client_without_its_audit() -> None:
    provider = _provider(FailingAudit())
    with pytest.raises(RegistrationError, match="audit"):
        await provider.register_client(_client("c-2", CLAUDE))
    assert await provider.get_client("c-2") is None


async def test_a_client_authorizes_only_with_its_own_callbacks_e4() -> None:
    """Two clients: each may use only the callbacks it registered, even though both are
    within the global allowlist."""
    provider = _provider(allowed=[*CLAUDE, "https://grok.com/*"])
    await provider.register_client(_client("c-a", [CLAUDE[0]]))
    await provider.register_client(_client("c-b", ["https://grok.com/cb"]))
    a = await provider.get_client("c-a")
    assert a is not None
    assert str(a.validate_redirect_uri(AnyUrl(CLAUDE[0]))) == CLAUDE[0]
    for other in ("https://grok.com/cb", CLAUDE[1], "https://claude.ai/other"):
        with pytest.raises(InvalidRedirectUriError):
            a.validate_redirect_uri(AnyUrl(other))


async def test_a_registration_from_before_the_upgrade_is_removed() -> None:
    """A client stored by FastMCP itself (no xomtra rules) is removed at its first use and
    registers again (ADR 126, PR 4a-3)."""
    provider = _provider(allowed=CLAUDE)
    stored = ProxyDCRClient(
        client_id="c-old",
        client_secret=None,
        redirect_uris=[AnyUrl(CLAUDE[0])],
        token_endpoint_auth_method="none",
        allowed_redirect_uri_patterns=CLAUDE,
        allow_unregistered_redirect_uris=True,
    )
    await provider._client_store.put(key="c-old", value=stored)
    assert await provider.get_client("c-old") is None
    assert await provider._client_store.get(key="c-old") is None
    # The removal is audited once; an unknown id writes nothing.
    assert await provider.get_client("c-unknown") is None
    removed = [r for r in provider._audit.records if r.tool == "connector:register_removed"]
    assert [(r.client_id, r.decision, r.outcome) for r in removed] == [("c-old", "denied", "ok")]
    # A client registered under the rules carries its mark and stays.
    await provider.register_client(_client("c-new", [CLAUDE[0]]))
    assert await provider.get_client("c-new") is not None


async def test_a_client_without_its_mark_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider()

    async def broken_put(**_: Any) -> None:
        raise OSError("store down")

    monkeypatch.setattr(provider._marks(), "put", broken_put)
    cid = f"c-mark-{uuid.uuid4().hex}"
    with pytest.raises(RegistrationError, match="stored"):
        await provider.register_client(_client(cid, CLAUDE))
    # Not left in the store until its next use.
    assert await provider._client_store.get(key=cid) is None
    assert await provider.get_client(cid) is None


class BrokenAudit(MemoryAuditSink):
    async def write(self, record: AuditRecord) -> None:
        raise OSError("disk full")


async def test_any_audit_failure_refuses_the_client() -> None:
    provider = _provider(BrokenAudit())
    with pytest.raises(RegistrationError, match="audit"):
        await provider.register_client(_client("c-4", CLAUDE))
    assert await provider.get_client("c-4") is None
    # The client is never stored: nothing to remove when the audit fails.
    c5 = f"c-5-{uuid.uuid4().hex}"  # FastMCP's store outlives one test
    provider = _provider(FailingAudit())
    with pytest.raises(RegistrationError, match="audit"):
        await provider.register_client(_client(c5, CLAUDE))
    assert await provider._client_store.get(key=c5) is None
    assert await provider.get_client(c5) is None


async def test_no_client_without_an_audit_sink() -> None:
    provider = _provider(audit=None)
    with pytest.raises(RegistrationError, match="audit"):
        await provider.register_client(_client("c-3", CLAUDE))
    assert await provider.get_client("c-3") is None


async def test_a_stored_client_with_a_refused_callback_registers_again() -> None:
    """A registration from before the upgrade with http://localhost is no client."""
    provider = _provider()
    for cid, uris in (
        ("c-localhost", ["http://localhost:3000/cb"]),
        ("c-scheme", ["myapp://cb"]),
        ("c-many", [f"https://claude.ai/cb{i}" for i in range(MAX_CALLBACKS + 1)]),
    ):
        stored = ProxyDCRClient(
            client_id=cid,
            client_secret=None,
            redirect_uris=[AnyUrl(u) for u in uris],
            token_endpoint_auth_method="none",
            allow_unregistered_redirect_uris=True,
        )
        await provider._client_store.put(key=cid, value=stored)
        assert await provider.get_client(cid) is None, cid


async def test_a_loopback_callback_may_change_its_port() -> None:
    provider = _provider()
    await provider.register_client(_client("c-app", ["http://127.0.0.1:4000/callback"]))
    app = await provider.get_client("c-app")
    assert app is not None
    assert app.validate_redirect_uri(AnyUrl("http://127.0.0.1:5123/callback"))
    with pytest.raises(InvalidRedirectUriError):
        app.validate_redirect_uri(AnyUrl("http://127.0.0.1:5123/other"))


async def test_no_synthetic_client_e5() -> None:
    """FastMCP itself would make up a client for the upstream client id; xomtra not."""
    provider = _provider()
    upstream = provider._upstream_client_id
    assert upstream == f"{BASE}/"
    assert await OAuthProxy.get_client(provider, upstream) is not None  # FastMCP would
    assert await provider.get_client(upstream) is None


async def test_a_url_client_id_is_never_fetched_e6(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[str] = []

    async def fetch(self: Any, client_id: str) -> None:
        fetched.append(client_id)

    monkeypatch.setattr(CIMDClientManager, "get_client", fetch)
    provider = _provider()
    url = "https://evil.example/client.json"
    assert await provider.get_client(url) is None
    # A client stored from a document by an older FastMCP is no client either.
    stored = ProxyDCRClient(
        client_id=url,
        client_secret=None,
        redirect_uris=[AnyUrl(CLAUDE[0])],
        token_endpoint_auth_method="none",
        cimd_document=CIMDDocument(client_id=url, redirect_uris=[CLAUDE[0]]),
    )
    await provider._client_store.put(key=url, value=stored)
    assert await provider.get_client(url) is None
    assert fetched == []


async def test_a_corrupt_mark_is_no_mark() -> None:
    """A mark that does not parse refuses and removes the client, never a 500."""
    provider = _provider()
    cid = f"c-corrupt-{uuid.uuid4().hex}"
    await provider.register_client(_client(cid, CLAUDE))
    await provider._client_storage.put(
        key=cid, value={"registered_at": "never"}, collection="xomtra-client-rules"
    )
    assert await provider.get_client(cid) is None
    assert await provider._client_store.get(key=cid) is None


async def test_grok_registers_with_the_default_settings() -> None:
    """Step 0b found Grok refused at /register: the Home Assistant sign-in now leaves the
    callback to the DCR rules and checks the platform at the confirmation (ADR 126 E)."""
    grok = "https://grok.com/connectors-oauth-exchange-code/"
    provider = _provider(allowed=Settings(auth_mode="none").allowed_client_redirect_uris)
    await provider.register_client(_client("c-grok", [grok]))
    client = await provider.get_client("c-grok")
    assert client is not None
    assert str(client.validate_redirect_uri(AnyUrl(grok))) == grok
    assert client.client_name == "grok.com"
    # The DCR rules still refuse what is no https or loopback callback.
    with pytest.raises(RegistrationError, match="https or loopback"):
        await provider.register_client(_client("c-http", ["http://grok.com/cb"]))
