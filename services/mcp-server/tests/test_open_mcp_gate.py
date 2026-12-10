"""The gate the open /mcp rests on (ADR 126 E, RM-043 PR 5; review of #303, high).

With the Home Assistant sign-in and XOMTRA_PUBLIC_REACH=direct, Caddy lets any client
reach /mcp (test_caddy_reach.py). What keeps an unconfirmed connector from data is the
policy gate: a pending connector carries no role, and without a role every tool but
whoami is hidden and refused before it runs. This file pins that chain for every tool
the server registers, not a hand-written list; the tool list itself is pinned by
test_authz_matrix_mcp.py (a new tool fails there until classified).
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.identity import identity_from_claims
from xomtra_mcp.server import create_server

ADMIN = "xomtra.Admin"
# Arguments a tool needs to get past argument validation to the policy gate.
ARGS: dict[str, dict[str, Any]] = {
    "describe_entity": {"entity_id": "sensor.temp"},
    "get_timeseries": {"entity_id": "sensor.temp"},
    "query_sql": {"sql": "SELECT 1"},
}


class StubData:
    """Answers every Data Lake call with an empty result."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *_a, **_k: {}


def server(roles: list[str], audit: MemoryAuditSink) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=roles)
    return create_server(settings, data=StubData(), audit=audit)  # type: ignore[arg-type]


PENDING = {"sub": "u2", "roles": [], "idp": "ha", "sid": "rt-1", "pairing_code": "123456"}


def test_a_pending_connector_carries_no_role() -> None:
    assert not identity_from_claims(PENDING, []).roles
    # The claims are minted by the server's own verifier and signed with its JWT key, a
    # client cannot add a role; that the verifier mints none while pending is pinned in
    # test_pending_connectors.py and test_negative_pending_connectors.py.


async def test_without_a_role_every_registered_tool_but_whoami_is_refused() -> None:
    async with Client(server([ADMIN], MemoryAuditSink())) as client:
        every = {t.name for t in await client.list_tools()}
    assert "whoami" in every
    assert len(every) > 1
    audit = MemoryAuditSink()
    async with Client(server([], audit)) as client:
        assert [t.name for t in await client.list_tools()] == ["whoami"]
        for name in sorted(every - {"whoami"}):
            with pytest.raises(ToolError, match="Access denied"):
                await client.call_tool(name, ARGS.get(name, {}))
    assert {r.tool for r in audit.records} == every - {"whoami"}
    assert {r.decision for r in audit.records} == {"denied"}
