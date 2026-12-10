"""What a client registered with any https callback gets (ADR 126 E, O10, O14; review
of xomtra#303, high finding on ``allowed_client_redirect_uris``).

The Home Assistant sign-in leaves the callback to the DCR rules (any https or loopback
callback, step 0b: Grok was refused with Claude's list). The limit is the confirmation:
a connector whose callback goes to a host that is not an allowed platform stays pending
for good. These tests pin that chain end to end with the default settings, against the
memory store and, with ``XOMTRA_TEST_PG_DSN``, the migrated audit database: a client
registered with an unknown host signs in, gets no role and no data, and neither its owner
nor an admin can confirm it; the same host as an allowed platform can be confirmed.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl, SecretStr

from xomtra_mcp.access import ADMIN, READER, pairing_code
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.ha_auth import HomeAssistantProvider
from xomtra_mcp.server import build_auth
from xomtra_testing.fake_ha import FakeHA

# Fixtures and helpers of the independent negative tests of pending connectors (#279),
# loaded by path (the tests are no package) under a name pytest does not collect.
_spec = importlib.util.spec_from_file_location(
    "_pending_connectors", Path(__file__).with_name("test_negative_pending_connectors.py")
)
assert _spec is not None
assert _spec.loader is not None
_pending = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _pending  # dataclasses look the module up
_spec.loader.exec_module(_pending)
KEY, Env = _pending.KEY, _pending.Env
_confirm, _server, _signer = _pending._confirm, _pending._server, _pending._signer
env, fake_ha, pg = _pending.env, _pending.fake_ha, _pending.pg
__all__ = ["env", "fake_ha", "pg"]  # fixtures used by name

EVIL = "https://evil.example/cb"
GROK = "https://grok.com/connectors-oauth-exchange-code/"


def _ha_settings(**kw: Any) -> Settings:
    return Settings(
        auth_mode="ha",
        access_mode="public",
        base_url="https://xomtra.example",  # type: ignore[arg-type]
        ha_url="http://ha.lan:8123",
        ha_auth_url="https://ha.example",
        jwt_signing_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr("pw"),
        **kw,
    )


def _built() -> HomeAssistantProvider:
    """The provider as the server builds it, with an audit in memory."""
    auth = build_auth(_ha_settings())
    assert isinstance(auth, HomeAssistantProvider)
    auth._audit = MemoryAuditSink()
    return auth


def _client(client_id: str, uri: str) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyUrl(uri)],
        client_name="Some App",
        token_endpoint_auth_method="none",
    )


@pytest.mark.parametrize("value", [None, "", " "])
async def test_the_default_registers_any_https_callback_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    """Unset or empty: the DCR rules only, never a wider rule than https or loopback."""
    if value is None:
        monkeypatch.delenv("XOMTRA_ALLOWED_CLIENT_REDIRECT_URIS", raising=False)
    else:
        monkeypatch.setenv("XOMTRA_ALLOWED_CLIENT_REDIRECT_URIS", value)
    auth = _built()
    assert auth._allowed_client_redirect_uris is None
    await auth.register_client(_client("c-evil", EVIL))
    await auth.register_client(_client("c-grok", GROK))
    for uri in ("http://evil.example/cb", "http://localhost:9/cb", "ftp://evil.example/cb"):
        with pytest.raises(RegistrationError):
            await auth.register_client(_client("c-bad", uri))


async def test_a_set_list_still_narrows_the_ha_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XOMTRA_ALLOWED_CLIENT_REDIRECT_URIS", GROK)
    auth = _built()
    await auth.register_client(_client("c-grok", GROK))
    with pytest.raises(RegistrationError):
        await auth.register_client(_client("c-evil", EVIL))


async def test_a_connector_of_an_unknown_host_never_gets_a_role(
    env: Any, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = _signer(env, fake_ha, monkeypatch)
    claims = await signer.sign_in("rt-evil", callback=EVIL)
    assert claims["roles"] == []
    row = env.row("rt-evil")
    assert row is not None
    assert (row["state"], row["role"], row["callback"]) == ("pending", None, EVIL)
    code = pairing_code(KEY, "rt-evil")
    # Neither the owner with the right code nor an admin confirms it.
    assert _confirm(env, "rt-evil", code) == "platform"
    assert _confirm(env, "rt-evil", code, role=ADMIN, by="ha:u1") == "platform"
    fresh = await signer.request("rt-evil")
    assert fresh is not None
    assert fresh.claims["roles"] == []
    mcp, _audit = _server(monkeypatch, {**fresh.claims, "upstream_claims": claims})
    async with Client(mcp) as client:
        for name, args in (("query_sql", {"sql": "SELECT 1"}), ("server_info", {})):
            with pytest.raises(ToolError):
                await client.call_tool(name, args)


async def test_the_same_host_as_an_allowed_platform_is_confirmed(
    env: Any, fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal above is the platform, not the sign-in: an admin adds the host."""
    assert env.gui.set_platform("evil.example", True, "adm") is True
    signer = _signer(env, fake_ha, monkeypatch)
    await signer.sign_in("rt-ok", callback=EVIL)
    assert _confirm(env, "rt-ok", pairing_code(KEY, "rt-ok")) == "ok"
    row = env.row("rt-ok")
    assert row is not None
    assert (row["state"], row["role"]) == ("confirmed", READER)
