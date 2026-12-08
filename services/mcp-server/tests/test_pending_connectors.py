"""Pending connectors (ADR 126 C, E; RM-043 PR 4a-1): a connector signs in pending,
without a role, with the callback of its sign-in; whoami shows only its pairing code;
it gets a role once confirmed with that code and ends unconfirmed after an hour."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from xomtra_mcp import ha_auth
from xomtra_mcp.access import (
    AccessStoreError,
    DirectoryEntry,
    MemoryAccessStore,
    pairing_code,
    pairing_hash,
)
from xomtra_mcp.ha_auth import HomeAssistantTokenVerifier, RoleMap
from xomtra_mcp.identity import identity_from_claims
from xomtra_testing.connectors import CALLBACK, signing_in
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha

ADMIN, READER = "xomtra.Admin", "xomtra.Reader"
MFA = {"mfa_modules": [{"id": "totp", "name": "Authenticator app", "enabled": True}]}
KEY = b"k" * 32


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        yield running


def _setup(
    fake: FakeHA, url: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[MemoryAccessStore, HomeAssistantTokenVerifier]:
    fake.results["auth/current_user"] = {
        "id": "u2",
        "name": "Petr",
        "is_owner": False,
        "is_admin": False,
        **MFA,
    }
    fake.results["auth/delete_refresh_token"] = None
    monkeypatch.setattr(ha_auth, "session_id", lambda _token: "rt-1")
    store = MemoryAccessStore()
    store.ha_user_seen("u1", "Jana", True)
    store.ha_user_seen("u2", "Petr", False)
    store.set_ha_user_role("u2", READER, "Jana")
    store.ha_directory_sync([DirectoryEntry("u1", True, True), DirectoryEntry("u2", True, False)])
    verifier = HomeAssistantTokenVerifier(
        ha_url=url,
        role_map=RoleMap(),
        store=store,
        require_mfa=True,
        cache_seconds=0,
        pairing_key=KEY,
    )
    return store, verifier


def test_the_pairing_code_is_six_digits_of_the_key_and_session() -> None:
    code = pairing_code(KEY, "rt-1")
    assert len(code) == 6
    assert code.isdigit()
    assert code == pairing_code(KEY, "rt-1")
    others = {pairing_code(KEY, f"rt-{i}") for i in range(50)}
    assert len(others) > 40  # varies with the session
    assert pairing_code(b"x" * 32, "rt-1") != code or pairing_code(b"y" * 32, "rt-1") != code


async def test_a_sign_in_is_pending_and_shows_only_its_code(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, verifier = _setup(*fake_ha, monkeypatch)
    with signing_in():
        claims = await verifier.checked_claims(VALID_TOKEN)
    code = pairing_code(KEY, "rt-1")
    assert claims["roles"] == []
    assert claims["pairing_code"] == code
    assert "name" not in claims
    assert "preferred_username" not in claims
    row = store.rows["rt-1"]
    assert (row.state, row.role, row.callback) == ("pending", None, CALLBACK)
    assert row.pairing_hash == pairing_hash("rt-1", code)
    ident = identity_from_claims(claims, [])
    assert (ident.roles, ident.pairing_code, ident.name) == ((), code, None)
    # Confirmed in the admin GUI with the code: the next check has the owner's role.
    assert store.confirm_session("rt-1", code, READER, "ha:u2", "ha:u2") == "ok"
    claims = await verifier.user_claims(VALID_TOKEN)
    assert claims is not None
    assert claims["roles"] == [READER]
    assert "pairing_code" not in claims


@pytest.mark.parametrize(
    "callback",
    [None, "http://claude.ai/cb", "myapp://cb", "https://user@claude.ai/cb", "http://localhost/cb"],
)
async def test_no_session_without_a_supported_callback(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch, callback: str | None
) -> None:
    store, verifier = _setup(*fake_ha, monkeypatch)
    with signing_in(callback), pytest.raises(ha_auth.RefusedError):
        await verifier.checked_claims(VALID_TOKEN)
    assert store.rows == {}


async def test_a_connector_unconfirmed_for_an_hour_ends(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, verifier = _setup(*fake_ha, monkeypatch)
    with signing_in():
        await verifier.checked_claims(VALID_TOKEN)
    store.rows["rt-1"].created_at = datetime.now(UTC) - timedelta(hours=1, seconds=1)
    assert await verifier.user_claims(VALID_TOKEN) is None


async def test_a_refresh_keeps_the_pending_state(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second exchange of the same session neither confirms nor changes it."""
    store, verifier = _setup(*fake_ha, monkeypatch)
    with signing_in():
        await verifier.checked_claims(VALID_TOKEN)
    with signing_in("https://grok.com/cb"):
        claims = await verifier.checked_claims(VALID_TOKEN)
    assert claims["roles"] == []
    assert store.rows["rt-1"].callback == CALLBACK


def test_the_memory_store_refuses_like_access_session_touch() -> None:
    store = MemoryAccessStore()
    good = pairing_hash("s", "123456")
    for callback, pairing in (
        ("ftp://claude.ai/cb", good),
        ("https://claude.ai/cb", None),
        ("https://claude.ai/cb", "x" * 64),
        ("https://claude.ai/cb", good.upper()),
    ):
        with pytest.raises(AccessStoreError):
            store.session_touch("s", "ha", "u", "U", 30, callback=callback, pairing=pairing)
    row = store.session_touch(
        "s", "ha", "u", "U", 30, callback="https://claude.ai/cb", pairing=good
    )
    assert (row.state, row.role) == ("pending", None)
    legacy = store.session_touch("old", "ha", "u", "U", 30)  # an older server: never confirmable
    assert (legacy.state, legacy.role, legacy.callback, legacy.pairing_hash) == (
        "pending",
        None,
        None,
        None,
    )


def test_fresh_session_claims_win_over_the_copy_from_the_sign_in() -> None:
    signed_in = {"sub": "u2", "roles": [], "idp": "ha", "sid": "rt-1", "pairing_code": "1"}
    now = {"sub": "u2", "roles": [READER], "idp": "ha", "sid": "rt-1", "name": "Petr"}
    ident = identity_from_claims({**now, "upstream_claims": signed_in}, [])
    assert (ident.roles, ident.pairing_code) == ((READER,), None)
    # Without a session id (Entra, personal tokens) the copy stays the source.
    entra: dict[str, Any] = {"tid": "t", "oid": "o", "roles": [ADMIN]}
    ident = identity_from_claims({"idp": "ha", "upstream_claims": entra}, [])
    assert ident.idp == "entra"


async def test_the_code_exchange_records_its_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []

    async def exchange(self: Any, client: Any, code: Any) -> str:
        seen.append(ha_auth._CALLBACK.get())
        return "token"

    monkeypatch.setattr(ha_auth.OAuthProxy, "exchange_authorization_code", exchange)
    provider = object.__new__(ha_auth.HomeAssistantProvider)

    class Code:
        redirect_uri = "https://claude.ai/api/mcp/auth_callback"

    assert await provider.exchange_authorization_code(None, Code()) == "token"  # type: ignore[arg-type]
    assert seen == [Code.redirect_uri]
    assert ha_auth._CALLBACK.get() is None
