"""Independent negative tests of the effective role in the MCP server (ADR 126 A, C, O13;
RM-043 PR 2a).

Written by another session than the change (ADR 104): ``XOMTRA_HA_ROLE_MAP`` can no
longer grant a role (only ``admin=xomtra.Admin`` or ``admin=`` and an empty ``user=``,
anything else stops the start); a connector session carries exactly its effective role,
never a role from the map or from HA's admin flag; the in-memory store applies the same
deadlines and principals as the SQL. The SQL side is in hacore's
``test_negative_effective_role_db.py``.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr, ValidationError

from xomtra_mcp.access import (
    DirectoryEntry,
    MemoryAccessStore,
    SessionAccess,
    SessionInfo,
)
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.ha_auth import (
    DEFAULT_ROLE_MAP,
    HomeAssistantTokenVerifier,
    RefusedError,
    RoleMap,
)
from xomtra_testing.connectors import ConfirmingAccessStore, signing_in
from xomtra_testing.fake_ha import FakeHA, running_fake_ha

ADMIN, READER = "xomtra.Admin", "xomtra.Reader"
BASE = "https://xomtra.example.org"
AUDIT = {"audit_pg_host": "postgres", "audit_pg_password": SecretStr("pw")}
MFA = {"mfa_modules": [{"id": "totp", "name": "Authenticator app", "enabled": True}]}

# Values that would hand out a role from the map (ADR 126 A forbids every one).
GRANTING_MAPS = (
    "admin=xomtra.Admin,user=xomtra.Reader",
    "user=xomtra.Reader",
    "user=xomtra.Admin",
    "admin=xomtra.Reader,user=",
    "admin=xomtra.Reader",
    "admin=xomtra.admin",
    "admin=XOMTRA.ADMIN",
    "admin=xomtra.Admin\u200b",
    "admin=xomtra.Admin.Custom",
    "admin=xomtra.Admin,admin=xomtra.Reader",  # the last one wins
    "admin=xomtra.Admin,user=,user=xomtra.Reader",
    "admin=xomtra.Admin;user=xomtra.Reader",
    "admin=xomtra.Admin,owner=xomtra.Admin",
    "admin=xomtra.Admin,system-admin=xomtra.Admin",
    "admin=xomtra.Admin=user",
)
ALLOWED_MAPS = {
    DEFAULT_ROLE_MAP: RoleMap(),
    "admin=,user=": RoleMap(admin=None),
    " ADMIN = xomtra.Admin , USER = ": RoleMap(),
    "admin=": RoleMap(admin=None),
    "": RoleMap(admin=None),  # an empty map refuses everyone (fail-closed)
    # A later empty user= takes back an earlier role: nothing is granted.
    "admin=xomtra.Admin,user=xomtra.Reader,user=": RoleMap(),
}


@pytest.fixture(autouse=True)
def _connector_sign_in() -> Iterator[None]:
    """Sign-ins as through the code exchange, with its callback (PR 4a-1)."""
    with signing_in():
        yield


@pytest.mark.parametrize("value", GRANTING_MAPS)
def test_role_map_cannot_grant_a_role(value: str) -> None:
    with pytest.raises(ValueError, match="XOMTRA_HA_ROLE_MAP"):
        RoleMap.parse(value)


@pytest.mark.parametrize(("value", "parsed"), ALLOWED_MAPS.items())
def test_role_map_allowed_values_grant_nothing_to_other_users(value: str, parsed: RoleMap) -> None:
    role_map = RoleMap.parse(value)
    assert role_map == parsed
    assert role_map.user is None
    assert role_map.admin in (None, ADMIN)


@pytest.mark.parametrize("value", GRANTING_MAPS)
def test_a_granting_role_map_stops_the_start(value: str) -> None:
    """Both services refuse their configuration, before any sign-in."""
    with pytest.raises(ValidationError, match="XOMTRA_HA_ROLE_MAP"):
        Settings(
            auth_mode="ha",
            base_url=BASE,  # type: ignore[arg-type]
            ha_url="http://ha.example.org:8123",
            jwt_signing_key=SecretStr("k" * 40),
            ha_role_map=value,
            **AUDIT,  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError, match="XOMTRA_HA_ROLE_MAP"):
        AdminSettings(
            auth_mode="ha",
            base_url=BASE,  # type: ignore[arg-type]
            ha_url="http://ha.example.org:8123",
            admin_session_key=SecretStr("s" * 40),
            ha_role_map=value,
        )


@pytest.mark.parametrize("value", GRANTING_MAPS)
def test_a_granting_role_map_from_the_environment_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("XOMTRA_HA_ROLE_MAP", value)
    with pytest.raises(ValidationError, match="XOMTRA_HA_ROLE_MAP"):
        Settings(
            auth_mode="ha",
            base_url=BASE,  # type: ignore[arg-type]
            ha_url="http://ha.example.org:8123",
            jwt_signing_key=SecretStr("k" * 40),
            **AUDIT,  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError, match="XOMTRA_HA_ROLE_MAP"):
        AdminSettings(
            auth_mode="ha",
            base_url=BASE,  # type: ignore[arg-type]
            ha_url="http://ha.example.org:8123",
            admin_session_key=SecretStr("s" * 40),
        )


# ---- the session carries its effective role only ---------------------------------------


def _state(
    effective: str | None,
    *,
    is_admin: bool = False,
    role: str | None = None,
    subject: str = "u1",
) -> SessionAccess:
    now = datetime.now(UTC)
    row = SessionInfo(
        "sid-1", "ha", subject, "Jana", now, now + timedelta(days=30), state="confirmed"
    )
    return SessionAccess(row, is_admin, role, True, effective)


def _verifier(**kwargs: object) -> HomeAssistantTokenVerifier:
    return HomeAssistantTokenVerifier(
        pairing_key=b"k" * 32,
        ha_url="http://127.0.0.1:9",
        role_map=kwargs.pop("role_map", RoleMap()),  # type: ignore[arg-type]
        store=MemoryAccessStore(),
        cache_seconds=0,
        **kwargs,  # type: ignore[arg-type]
    )


async def _roles(verifier: HomeAssistantTokenVerifier, state: SessionAccess) -> list[str] | None:
    try:
        claims = await verifier.session_claims(state)
    except RefusedError:
        return None
    return list(claims["roles"])


async def test_an_ha_admin_gets_the_effective_role_not_the_map() -> None:
    """HA's admin flag and the map only allow; the role is the effective one."""
    verifier = _verifier()
    assert await _roles(verifier, _state(READER, is_admin=True)) == [READER]
    assert await _roles(verifier, _state(None, is_admin=True)) is None
    assert await _roles(verifier, _state(ADMIN, is_admin=True)) == [ADMIN]


async def test_a_listed_role_does_not_replace_the_effective_role() -> None:
    verifier = _verifier()
    # The admin page gave Reader; the effective role (e.g. directory too old) is none.
    assert await _roles(verifier, _state(None, role=READER)) is None
    # An effective role the user's own role does not allow is not taken either.
    assert await _roles(verifier, _state(ADMIN, role=None)) is None
    assert await _roles(verifier, _state(READER, role=READER)) == [READER]


async def test_the_map_and_the_allowed_users_still_refuse() -> None:
    refuse_admins = _verifier(role_map=RoleMap(admin=None))
    assert await _roles(refuse_admins, _state(ADMIN, is_admin=True)) is None
    only_other = _verifier(allowed_users=["someone-else"])
    assert await _roles(only_other, _state(ADMIN, is_admin=True)) is None
    assert await _roles(only_other, _state(READER, role=READER)) is None


async def test_an_ended_or_deactivated_session_gets_no_role() -> None:
    verifier = _verifier()
    state = _state(ADMIN, is_admin=True)
    state.session.revoked_at = datetime.now(UTC)
    assert await _roles(verifier, state) is None
    state = _state(ADMIN, is_admin=True)
    state.session.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert await _roles(verifier, state) is None
    state = _state(ADMIN, is_admin=True)
    state.is_active = False
    assert await _roles(verifier, state) is None


# ---- the in-memory store mirrors the SQL -----------------------------------------------


def _store() -> MemoryAccessStore:
    store = ConfirmingAccessStore()
    store.ha_user_seen("a", "Alena", True)
    store.ha_user_seen("r", "Radek", False)
    store.set_ha_user_role("r", READER, "Alena")
    return store


def test_memory_store_spoofed_principals_have_no_role() -> None:
    store = _store()
    store.directory_listed_at = datetime.now(UTC) - timedelta(days=40)
    for p in ("HA:a", " ha:a", "ha:a ", "ha-ingress:a", "a", "entra:a", ""):
        assert store.owner_role(p) is None, p
    # ADR 126 C2 (review of #264, H1): after 30 days nobody has a role.
    assert (store.owner_role("ha:a"), store.owner_role("ha:r")) == (None, None)
    store.directory_listed_at = datetime.now(UTC) - timedelta(days=20)
    assert (store.owner_role("ha:a"), store.owner_role("ha:r")) == (READER, READER)


def test_memory_store_deadlines_and_deactivation() -> None:
    store = _store()
    store.session_touch("s-a", "ha", "a", "Alena", 180)
    store.session_touch("s-r", "ha", "r", "Radek", 180)

    def roles() -> tuple[str | None, str | None]:
        a, r = store.session_check("s-a"), store.session_check("s-r")
        assert a is not None
        assert r is not None
        return a.effective_role, r.effective_role

    store.directory_listed_at = datetime.now(UTC) - timedelta(days=7, seconds=5)
    assert roles() == (READER, READER)
    store.directory_listed_at = datetime.now(UTC) - timedelta(days=30, seconds=5)
    assert roles() == (None, None)  # C2: whoami after 30 days
    # A fresh listing that shows Alena deactivated: nothing, not even Reader.
    store.ha_directory_sync([DirectoryEntry("a", False, True), DirectoryEntry("r", True, False)])
    assert roles() == (None, READER)
    # The connector cannot raise Radek's admin flag.
    store.ha_user_seen_connector("r", "Radek", True)
    assert roles() == (None, READER)


# ---- a whole sign-in through the verifier ----------------------------------------------


def _ha_token(refresh_token_id: str) -> str:
    """An HA-like access token whose ``iss`` names its refresh token (the session)."""

    def part(data: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256'})}.{part({'iss': refresh_token_id})}.c2ln"


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        yield running


async def test_requests_after_a_sign_in_carry_the_effective_role(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """An HA administrator whose directory is 8 days old signs in: every request after
    the sign-in is Reader, even though HA still calls the user an administrator."""
    fake, url = fake_ha
    token = _ha_token("rt-1")
    fake.token = token
    fake.results["auth/current_user"] = {
        "id": "u1",
        "name": "Jana",
        "is_owner": False,
        "is_admin": True,
        **MFA,
    }
    store = ConfirmingAccessStore()
    store.directory_listed_at = datetime.now(UTC) - timedelta(days=8)
    verifier = HomeAssistantTokenVerifier(
        pairing_key=b"k" * 32,
        ha_url=url,
        role_map=RoleMap(),
        store=store,
        require_mfa=True,
        cache_seconds=0,
    )
    await verifier.checked_claims(token)  # the sign-in records the session
    checked = await verifier.verify_token(token)
    assert checked is not None
    assert checked.claims["roles"] == [READER]
    store.directory_listed_at = datetime.now(UTC) - timedelta(days=40)
    # C2 (review of #264, H1): after 30 days no role, the request is refused.
    assert await verifier.verify_token(token) is None


async def test_the_sign_in_reports_the_effective_role(fake_ha: tuple[FakeHA, str]) -> None:
    """A user without an effective role (directory older than 30 days) is refused at the
    sign-in, and an administrator with an old directory signs in as Reader: the sign-in's
    claims and the audit of ``connector:sign_in`` name the role the requests get."""
    fake, url = fake_ha
    token = _ha_token("rt-2")
    fake.token = token
    fake.results["auth/current_user"] = {
        "id": "u1",
        "name": "Jana",
        "is_owner": False,
        "is_admin": True,
        **MFA,
    }
    store = ConfirmingAccessStore()
    store.directory_listed_at = datetime.now(UTC) - timedelta(days=8)
    verifier = HomeAssistantTokenVerifier(
        pairing_key=b"k" * 32,
        ha_url=url,
        role_map=RoleMap(),
        store=store,
        require_mfa=True,
        cache_seconds=0,
        audit=MemoryAuditSink(),
    )
    claims = await verifier.checked_claims(token)
    assert claims["roles"] == [READER]


async def test_a_user_without_an_effective_role_is_refused_at_the_sign_in(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """N264-2: a user with a role on the page Users but a directory older than 30 days
    is refused at the sign-in, not only at the first request."""
    fake, url = fake_ha
    token = _ha_token("rt-3")
    fake.token = token
    fake.results["auth/current_user"] = {
        "id": "u2",
        "name": "Petr",
        "is_owner": False,
        "is_admin": False,
        **MFA,
    }
    store = ConfirmingAccessStore()
    store.ha_user_seen("u2", "Petr", False)
    store.set_ha_user_role("u2", READER, "admin")
    store.directory_listed_at = datetime.now(UTC) - timedelta(days=31)
    verifier = HomeAssistantTokenVerifier(
        pairing_key=b"k" * 32,
        ha_url=url,
        role_map=RoleMap(),
        store=store,
        require_mfa=True,
        cache_seconds=0,
    )
    with pytest.raises(RefusedError):
        await verifier.checked_claims(token)
    assert await verifier.verify_token(token) is None
    # With a fresh directory the same user signs in as Reader.
    store.directory_listed_at = datetime.now(UTC)
    claims = await verifier.checked_claims(token)
    assert claims["roles"] == [READER]
