"""OAuth clients of connectors (ADR 126 E; RM-043 PR 4a-2): registration rules,
callbacks bound to their registration, no synthetic client, no CIMD, the consent page
names the callback hosts."""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp.server.auth.oauth_proxy.models import ProxyDCRClient
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyUrl

from xomtra_mcp.audit import AuditError, AuditRecord, MemoryAuditSink
from xomtra_mcp.clients import MAX_CALLBACKS, callback_hosts, callback_refused
from xomtra_mcp.ha_auth import HomeAssistantProvider, RoleMap

BASE = "https://xomtra.example.com"
CLAUDE = ["https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"]


class FailingAudit(MemoryAuditSink):
    async def write(self, record: AuditRecord) -> None:
        raise AuditError("down")


def _provider(audit: Any = None, allowed: list[str] | None = None) -> HomeAssistantProvider:
    return HomeAssistantProvider(
        base_url=BASE,
        ha_url="http://ha.invalid",
        ha_auth_url="http://ha.invalid",
        jwt_signing_key="k" * 40,
        role_map=RoleMap(),
        allowed_client_redirect_uris=allowed,
        audit=audit,
    )


def _client(client_id: str, uris: list[str], name: str | None = "Some App") -> Any:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyUrl(u) for u in uris],
        client_name=name,
        token_endpoint_auth_method="none",  # noqa: S106 - a method name, no secret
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


async def test_a_registration_from_before_the_upgrade_is_bound_too() -> None:
    """A client stored by FastMCP itself (no xomtra rules) still uses only its callback."""
    provider = _provider(allowed=CLAUDE)
    stored = ProxyDCRClient(
        client_id="c-old",
        client_secret=None,
        redirect_uris=[AnyUrl(CLAUDE[0])],
        token_endpoint_auth_method="none",  # noqa: S106 - a method name, no secret
        allowed_redirect_uri_patterns=CLAUDE,
        allow_unregistered_redirect_uris=True,
    )
    await provider._client_store.put(key="c-old", value=stored)
    old = await provider.get_client("c-old")
    assert old is not None
    with pytest.raises(InvalidRedirectUriError):
        old.validate_redirect_uri(AnyUrl(CLAUDE[1]))


async def test_no_synthetic_client_e5() -> None:
    provider = _provider()
    assert await provider.get_client(f"{BASE}/") is None


async def test_a_url_client_id_is_never_fetched_e6() -> None:
    provider = _provider()
    assert provider._cimd_manager is None
    assert await provider.get_client("https://evil.example/client.json") is None
