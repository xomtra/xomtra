"""Negative tests: the connector never uses the admin GUI's access-list functions (#205).

Written by a session other than the author of the change (ADR 103/104). The database
role of the MCP server no longer may call ``access.ha_user_seen()`` or
``access.entra_user_seen()``; these tests make sure the MCP server's own code paths (HA
sign-in, Entra roles) do not call them either, so the narrower grant cannot break the
connector, and that a store which records the connector's sign-ins never raises the
admin flag or reactivates a user.
"""

from __future__ import annotations

import ast
import re
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from xomtra_mcp import ha_auth
from xomtra_mcp.access import DirectoryEntry, EntraRoles, MemoryAccessStore
from xomtra_mcp.ha_auth import HomeAssistantTokenVerifier, RoleMap
from xomtra_mcp.identity import identity_from_claims
from xomtra_testing.connectors import signing_in
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha
from xomtra_testing.roles import give_role

ADMIN_USER = {"id": "u1", "name": "Jana", "is_owner": False, "is_admin": True}
MFA = {"mfa_modules": [{"id": "totp", "name": "Authenticator app", "enabled": True}]}
SRC = Path(__file__).resolve().parents[1] / "src" / "xomtra_mcp"
ADMIN_ONLY = {"ha_user_seen", "entra_user_seen", "ha_directory_sync", "principal_role"}


@pytest.fixture(autouse=True)
def _connector_sign_in() -> Iterator[None]:
    """Sign-ins as through the code exchange, with its callback (PR 4a-1)."""
    with signing_in():
        yield


class ConnectorOnly(MemoryAccessStore):
    """A store that refuses what the MCP server's database role may no longer call."""

    def ha_user_seen(self, *args: Any) -> str | None:
        raise AssertionError("the connector called ha_user_seen")

    def entra_user_seen(self, *args: Any) -> str | None:
        raise AssertionError("the connector called entra_user_seen")


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        yield running


async def test_ha_sign_in_uses_only_the_connector_function(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {**ADMIN_USER, **MFA}
    monkeypatch.setattr(ha_auth, "session_id", lambda _token: "rt-1")
    store = ConnectorOnly()
    verifier = HomeAssistantTokenVerifier(
        pairing_key=b"k" * 32,
        ha_url=url,
        role_map=RoleMap(),
        store=store,
        require_mfa=True,
        cache_seconds=0,
    )
    await verifier.checked_claims(VALID_TOKEN)
    assert store.users["u1"].is_admin


async def test_entra_roles_use_only_the_connector_function() -> None:
    store = ConnectorOnly()
    roles = EntraRoles(store, ttl=0)
    ident = identity_from_claims({"tid": "t", "oid": "a", "roles": ["xomtra.Admin"]}, [])
    assert await roles(ident) == ()
    assert store.entra["entra:t:a"].role is None


def test_mcp_server_code_calls_admin_functions_only_from_the_admin_gui() -> None:
    """Outside admin/ (the admin GUI, its own database role) no code reaches the functions
    the MCP server's role lost: no attribute, name or string with their names (getattr,
    SQL text), except the store method of the same name that wraps the SQL. A tripwire
    for literal uses only (names built at run time pass); the gate is the database grant
    sweep in packages/hacore/tests/test_negative_connector_access_db.py."""
    sql = re.compile(r"access\.(" + "|".join(sorted(ADMIN_ONLY)) + r")\s*\(")
    offenders = []
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC)
        if rel.parts[0] == "admin":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {
            id(n.body[0].value)
            for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and n.body
            and isinstance(n.body[0], ast.Expr)
            and isinstance(n.body[0].value, ast.Constant)
        }
        allowed: dict[int, str] = {}  # line of a string -> the store method it is in
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef):
                for node in ast.walk(fn):
                    if isinstance(node, ast.Constant):
                        allowed[node.lineno] = fn.name
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in ADMIN_ONLY:
                offenders.append(f"{rel}:{node.lineno} .{node.attr}")
            elif isinstance(node, ast.Name) and node.id in ADMIN_ONLY:
                offenders.append(f"{rel}:{node.lineno} {node.id}")
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docs
            ):
                names = {m.group(1) for m in sql.finditer(node.value)}
                if node.value in ADMIN_ONLY:
                    names.add(node.value)
                if names - {allowed.get(node.lineno)}:
                    offenders.append(f"{rel}:{node.lineno} {sorted(names)}")
    assert offenders == []


def test_memory_store_matches_the_database_rules() -> None:
    """MemoryAccessStore (tests, dev) follows migration 0006: no raise, no reactivation,
    an Entra user first seen by the connector has no role."""
    store = MemoryAccessStore()
    store.ha_user_seen("r", "Rita", False)
    store.set_ha_user_role("r", "xomtra.Reader", "admin")
    store.ha_user_seen("off", "Otto", False)
    store.set_ha_user_role("off", "xomtra.Reader", "admin")
    store.ha_directory_sync([DirectoryEntry("r", True, False), DirectoryEntry("off", False, False)])
    for _ in range(2):
        store.ha_user_seen_connector("r", "Rita", True)
        store.ha_user_seen_connector("off", "Otto", True)
    assert store.principal_role("ha:r") == "xomtra.Reader"
    assert store.principal_role("ha:off") is None
    assert not store.users["off"].is_active
    store.entra_user_seen("entra:t:off", "O", "o", None)
    give_role(store, "entra:t:off", "xomtra.Admin", "test")  # ADR 126 A2: no seeding
    store.entra["entra:t:off"].is_active = False
    assert store.entra_user_seen_connector("entra:t:off", "O", "o") is None
    assert not store.entra["entra:t:off"].is_active
    assert store.entra_user_seen_connector("entra:t:new", "N", "n") is None
    assert store.entra["entra:t:new"].role is None
