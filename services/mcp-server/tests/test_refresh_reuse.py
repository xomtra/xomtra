"""A refresh token used twice ends the whole grant (FastMCP 4.2.11, docs/security.md)."""

from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any

import pytest
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.oauth_proxy import proxy as fastmcp_proxy
from fastmcp.server.auth.oauth_proxy.models import ClientCode
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import SecretStr

from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.audit import AuditError, AuditRecord, MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.ha_auth import HomeAssistantProvider, RoleMap
from xomtra_mcp.server import build_auth

BASE = "https://xomtra.example.com"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
# FastMCP keeps its state in files that all tests share: ids of this run only.
RUN = uuid.uuid4().hex
CLIENT = OAuthClientInformationFull(client_id=f"client-{RUN}", redirect_uris=[CALLBACK])  # type: ignore[list-item]


@pytest.fixture
async def provider(monkeypatch: pytest.MonkeyPatch) -> HomeAssistantProvider:
    provider = HomeAssistantProvider(
        base_url=BASE,
        ha_url="http://ha.invalid",
        ha_auth_url="http://ha.invalid",
        jwt_signing_key="k" * 40,
        role_map=RoleMap(),
        audit=MemoryAuditSink(),
        store=MemoryAccessStore(),
    )

    provider.get_routes(mcp_path="/mcp")  # sets up the signing of the tokens

    # The checks of the user and the session have their own tests; here both pass.
    async def claims(_tokens: dict[str, Any]) -> dict[str, Any]:
        return {"sub": "u2"}

    async def verify(token: str) -> AccessToken:
        return AccessToken(
            token=token, client_id=str(CLIENT.client_id), scopes=[], claims={"sub": "u2"}
        )

    monkeypatch.setattr(provider, "_extract_upstream_claims", claims)
    monkeypatch.setattr(provider._token_validator, "verify_token", verify)
    return provider


async def _sign_in(provider: HomeAssistantProvider, ha_access: str = "ha-access") -> OAuthToken:
    now, code_id = time.time(), uuid.uuid4().hex
    await provider._code_store.put(
        key=code_id,
        value=ClientCode(
            code=code_id,
            client_id=str(CLIENT.client_id),
            redirect_uri=CALLBACK,
            code_challenge="c",
            code_challenge_method="S256",
            scopes=[],
            idp_tokens={"access_token": ha_access, "refresh_token": "ha-refresh"},
            expires_at=now + 60,
            created_at=now,
        ),
    )
    code = await provider.load_authorization_code(CLIENT, code_id)
    assert code is not None
    return await provider.exchange_authorization_code(CLIENT, code)


async def _refresh(provider: HomeAssistantProvider, token: str | None) -> OAuthToken | None:
    """The new tokens, or None when the refresh token is refused."""
    assert token is not None
    loaded = await provider.load_refresh_token(CLIENT, token)
    if loaded is None:
        return None
    try:
        return await provider.exchange_refresh_token(CLIENT, loaded, [])
    except TokenError:
        return None


async def test_a_refresh_token_replayed_later_ends_the_grant(
    provider: HomeAssistantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await _sign_in(provider)
    second = await _refresh(provider, first.refresh_token)
    assert second is not None
    assert await provider.load_access_token(second.access_token) is not None
    monkeypatch.setattr(fastmcp_proxy, "_REFRESH_REUSE_GRACE_SECONDS", -1.0)
    assert await _refresh(provider, first.refresh_token) is None
    # Whoever holds the newer tokens, the thief or the client, has to sign in again.
    assert await provider.load_access_token(second.access_token) is None
    assert await _refresh(provider, second.refresh_token) is None
    assert isinstance(provider._audit, MemoryAuditSink)
    # One record, also when the old token comes back once more.
    assert await _refresh(provider, first.refresh_token) is None
    [record] = provider._audit.records
    assert (record.tool, record.decision) == ("connector:refresh_reused", "denied")
    assert record.client_id == CLIENT.client_id
    assert str(first.refresh_token) not in str(record)


async def test_the_grant_ends_without_the_audit(
    provider: HomeAssistantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def write(_record: AuditRecord) -> None:
        raise AuditError("Audit database unavailable")

    first = await _sign_in(provider)
    second = await _refresh(provider, first.refresh_token)
    assert second is not None
    monkeypatch.setattr(provider._audit, "write", write)
    monkeypatch.setattr(fastmcp_proxy, "_REFRESH_REUSE_GRACE_SECONDS", -1.0)
    assert await _refresh(provider, first.refresh_token) is None
    assert await provider.load_access_token(second.access_token) is None


@pytest.mark.parametrize("store", ["_rotated_refresh_store", "_upstream_token_store"])
async def test_the_grant_ends_when_a_read_for_the_record_fails(
    provider: HomeAssistantProvider, monkeypatch: pytest.MonkeyPatch, store: str
) -> None:
    first = await _sign_in(provider)
    second = await _refresh(provider, first.refresh_token)
    assert second is not None
    target = getattr(provider, store)
    read, calls = target.get, 0

    async def fails_once(**kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("store down")
        return await read(**kwargs)

    monkeypatch.setattr(fastmcp_proxy, "_REFRESH_REUSE_GRACE_SECONDS", -1.0)
    with monkeypatch.context() as patch:
        patch.setattr(target, "get", fails_once)
        assert await _refresh(provider, first.refresh_token) is None
    assert calls > 1
    assert await provider.load_access_token(second.access_token) is None


async def test_a_retried_refresh_does_not_end_the_grant(provider: HomeAssistantProvider) -> None:
    first = await _sign_in(provider)
    second = await _refresh(provider, first.refresh_token)
    assert second is not None
    # A client that lost the answer tries again at once: refused, but still signed in.
    assert await _refresh(provider, first.refresh_token) is None
    assert await provider.load_access_token(second.access_token) is not None
    assert await _refresh(provider, second.refresh_token) is not None
    assert isinstance(provider._audit, MemoryAuditSink)
    assert provider._audit.records == []


async def test_the_session_of_an_ended_grant_stays_listed(
    provider: HomeAssistantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A known limit (docs/security.md): only the tokens end, the page AI assistants lists
    the connector until its session expires or an administrator disconnects it."""
    store, sid = provider._verifier.store, f"rt-{RUN}"
    assert store is not None
    store.session_touch(sid, "ha", "u2", "Petr", 30, callback=CALLBACK, pairing="0" * 64)
    payload = base64.urlsafe_b64encode(json.dumps({"iss": sid}).encode()).decode()
    first = await _sign_in(provider, f"x.{payload}.x")
    second = await _refresh(provider, first.refresh_token)
    assert second is not None
    monkeypatch.setattr(fastmcp_proxy, "_REFRESH_REUSE_GRACE_SECONDS", -1.0)
    assert await _refresh(provider, first.refresh_token) is None
    assert await provider.load_access_token(second.access_token) is None
    assert [(s.id, s.active()) for s in store.sessions()] == [(sid, True)]
    assert isinstance(provider._audit, MemoryAuditSink)
    [record] = provider._audit.records
    assert (record.subject, record.arguments) == ("u2", {"session": sid})


def test_with_entra_id_the_end_is_only_logged() -> None:
    """A known limit (docs/security.md): FastMCP's own provider ends the grant, unaudited."""
    provider = build_auth(
        Settings(
            auth_mode="entra",
            access_mode="public",
            base_url=BASE,  # type: ignore[arg-type]
            jwt_signing_key=SecretStr("k" * 40),
            entra_tenant_id="00000000-0000-0000-0000-000000000001",
            entra_client_id="00000000-0000-0000-0000-000000000002",
            entra_client_secret=SecretStr("secret"),
            audit_pg_host="db.invalid",
            audit_pg_password=SecretStr("x"),
        )
    )
    fastmcp_own = fastmcp_proxy.OAuthProxy._end_grant_on_refresh_reuse
    assert type(provider)._end_grant_on_refresh_reuse is fastmcp_own
    assert HomeAssistantProvider._end_grant_on_refresh_reuse is not fastmcp_own
