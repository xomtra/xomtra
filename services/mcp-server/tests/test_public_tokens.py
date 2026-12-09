"""Personal tokens on /mcp of the public mode (ADR 126 O16, E15; RM-043 PR 4a-3): the
shape of the bearer decides, an ``xmt_`` token is checked only against the token store."""

from __future__ import annotations

import pytest

from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.ha_auth import HomeAssistantProvider, RoleMap
from xomtra_mcp.tokens import MemoryTokenStore, PersonalTokenVerifier

READER = "xomtra.Reader"


def _provider(store: MemoryTokenStore | None) -> HomeAssistantProvider:
    provider = HomeAssistantProvider(
        base_url="https://xomtra.example.com",
        ha_url="http://ha.invalid",
        ha_auth_url="http://ha.invalid",
        jwt_signing_key="k" * 40,
        role_map=RoleMap(),
        audit=MemoryAuditSink(),
        tokens=PersonalTokenVerifier(store, cache_seconds=0) if store is not None else None,
    )
    provider.get_routes()  # FastMCP's JWT issuer, as the server sets it up
    return provider


async def test_a_personal_token_works_on_mcp_and_ends_when_revoked() -> None:
    store = MemoryTokenStore()
    info, token = store.issue(
        owner="Jana", description="laptop", role=READER, created_by="ha:u1", expires_at=None
    )
    provider = _provider(store)
    access = await provider.load_access_token(token)
    assert access is not None
    assert access.claims["roles"] == [READER]
    assert access.claims["idp"] == "token"
    store.revoke(info.id, "ha:u1")
    assert await provider.load_access_token(token) is None


@pytest.mark.parametrize(
    "bearer",
    ["xmt_", "xmt_x", "xmt_abc_def", "xmt_eyJhbGciOiJIUzI1NiJ9.e30.x", "XMT_abc_def"],
)
async def test_a_token_of_the_wrong_shape_is_refused(bearer: str) -> None:
    provider = _provider(MemoryTokenStore())
    assert await provider.load_access_token(bearer) is None


async def test_a_jwt_with_the_prefix_is_never_checked_as_a_jwt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _provider(MemoryTokenStore())
    jwt = provider.jwt_issuer.issue_access_token(client_id="c", scopes=[], jti="j", expires_in=600)
    checked: list[str] = []

    def verify(token: str, **_: object) -> dict[str, object]:
        checked.append(token)
        raise ValueError("not ours")

    monkeypatch.setattr(provider.jwt_issuer, "verify_token", verify)
    assert await provider.load_access_token("xmt_" + jwt) is None
    assert checked == []


async def test_without_a_token_store_no_personal_token_passes() -> None:
    provider = _provider(None)
    assert await provider.load_access_token("xmt_abc_def") is None
