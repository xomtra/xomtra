"""Authorization matrix of the MCP server (ADR 103, 3a).

Every MCP tool x every role -> listed and callable, or refused and audited; and the HTTP
endpoint x missing or forged credentials -> 401. The table below is the specification:
a new tool fails ``test_every_tool_is_in_the_matrix`` until it is classified here.

The tools run against a stub of the Data Lake: the matrix tests the policy gate (the
audit decision), not the results (those have their own tests).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic import SecretStr

from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server
from xomtra_mcp.tokens import MemoryTokenStore

ADMIN, READER = "xomtra.Admin", "xomtra.Reader"
NONE = "(no role)"
ANY = frozenset({ADMIN, READER, NONE})
DATA = frozenset({ADMIN, READER})

# ---- the specification ---------------------------------------------------------------

#: tool -> roles that may list and call it (NONE: signed in without a known role).
TOOLS: dict[str, frozenset[str]] = {
    "whoami": ANY,
    "server_info": DATA,
    "ha_overview": frozenset({ADMIN}),
    "search_catalog": DATA,
    "describe_entity": DATA,
    "list_views": DATA,
    "get_timeseries": DATA,
    "query_sql": DATA,
    "get_findings": DATA,
    "get_weekly_summary": DATA,
    "get_brief": DATA,
}

#: Arguments a tool needs to get past argument validation to the policy gate.
ARGS: dict[str, dict[str, Any]] = {
    "describe_entity": {"entity_id": "sensor.temp"},
    "get_timeseries": {"entity_id": "sensor.temp"},
    "query_sql": {"sql": "SELECT 1"},
}

#: Roles as the identity carries them, per row of the matrix.
IDENTITIES: dict[str, tuple[list[str], str]] = {
    # case -> (roles of the identity, column of TOOLS that applies)
    "Admin": ([ADMIN], ADMIN),
    "Reader": ([READER], READER),
    "no role": ([], NONE),
    "unknown role": (["xomtra.Writer"], NONE),
    "role in another case": (["xomtra.admin"], NONE),
    # Roles are never merged (ADR 126, 127), also with one xomtra does not know.
    "two roles": ([ADMIN, READER], NONE),
    "a known and an unknown role": ([READER, "xomtra.Writer"], NONE),
}


class StubData:
    """Answers every Data Lake call with an empty result."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *_a, **_k: {}


def server(roles: list[str], audit: MemoryAuditSink, **kwargs: Any) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=roles)  # type: ignore[arg-type]
    return create_server(settings, data=StubData(), audit=audit, **kwargs)  # type: ignore[arg-type]


# ---- tools x roles -------------------------------------------------------------------


async def test_every_tool_is_in_the_matrix() -> None:
    """A new tool fails here until it is classified in TOOLS."""
    async with Client(server([ADMIN], MemoryAuditSink())) as client:
        names = {t.name for t in await client.list_tools()}
    assert names == set(TOOLS), "classify new or removed MCP tools in TOOLS"


@pytest.mark.parametrize("case", sorted(IDENTITIES))
async def test_tools_by_role(case: str) -> None:
    roles, column = IDENTITIES[case]
    audit = MemoryAuditSink()
    async with Client(server(roles, audit)) as client:
        listed = {t.name for t in await client.list_tools()}
        allowed = {name for name, who in TOOLS.items() if column in who}
        assert listed == allowed, case
        for name in TOOLS:
            before = len(audit.records)
            if name in allowed:
                await client.call_tool(name, ARGS.get(name, {}), raise_on_error=False)
            else:
                with pytest.raises(ToolError, match="Access denied"):
                    await client.call_tool(name, ARGS.get(name, {}))
            # Every call is audited once, with the decision of the matrix.
            new = audit.records[before:]
            assert [r.tool for r in new] == [name], (case, name)
            expected = "allowed" if name in allowed else "denied"
            assert new[0].decision == expected, (case, name, new[0])


async def test_reader_fails_closed_until_its_settings_are_read() -> None:
    """The admin may have hidden more than the policy's defaults (ADR 097)."""

    def store_down() -> dict[str, Any]:
        raise RuntimeError("database down")

    audit = MemoryAuditSink()
    unread = CachedReaderFilter(store_down)
    async with Client(server([READER], audit, reader_filter=unread)) as client:
        assert {t.name for t in await client.list_tools()} == {"whoami"}
        with pytest.raises(ToolError, match="Access denied"):
            await client.call_tool("query_sql", ARGS["query_sql"])
    async with Client(server([ADMIN], MemoryAuditSink(), reader_filter=unread)) as client:
        # Admin is fixed and never read from the database.
        assert {t.name for t in await client.list_tools()} == set(TOOLS)


# ---- HTTP endpoint x credentials (local access mode, personal tokens) ----------------

AUDIT_DB = {"audit_pg_host": "postgres", "audit_pg_password": SecretStr("pw")}
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "matrix", "version": "0"},
    },
}
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


@asynccontextmanager
async def http_client(store: MemoryTokenStore) -> AsyncIterator[httpx2.AsyncClient]:
    settings = Settings(access_mode="local", **AUDIT_DB)  # type: ignore[arg-type]
    srv = create_server(
        settings, tokens=store, audit=MemoryAuditSink(), reader_filter=CachedReaderFilter(dict)
    )
    app = srv.http_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c,
    ):
        yield c


def changed(token: str) -> str:
    """The token with its last character replaced by a different one."""
    return token[:-1] + ("y" if token.endswith("x") else "x")


def issue(store: MemoryTokenStore, expires_at: datetime | None = None) -> tuple[str, str]:
    info, token = store.issue(
        owner="jana", description="matrix", role=ADMIN, created_by=None, expires_at=expires_at
    )
    return info.id, token


async def test_endpoint_refuses_missing_or_forged_credentials() -> None:
    store = MemoryTokenStore()
    token_id, token = issue(store)
    revoked_id, revoked = issue(store)
    store.revoke(revoked_id, "matrix")
    _, expired = issue(store, datetime.now(UTC) - timedelta(minutes=1))
    forged_identity = {
        "x-remote-user-id": "u-admin",
        "x-remote-user-groups": "system-admin",
        "x-xomtra-user": "admin",
        "x-forwarded-user": "admin",
    }
    cases = {
        "no credentials": {},
        "forged identity headers": forged_identity,
        "unknown token": {"authorization": "Bearer xmt_nope_nope"},
        "token without scheme": {"authorization": token},
        "basic scheme": {"authorization": f"Basic {token}"},
        "token in another header": {"x-api-key": token},
        "revoked token": {"authorization": f"Bearer {revoked}"},
        "expired token": {"authorization": f"Bearer {expired}"},
        "token with a changed character": {"authorization": f"Bearer {changed(token)}"},
    }
    async with http_client(store) as client:
        for case, headers in cases.items():
            resp = await client.post("/mcp", json=INIT, headers=MCP_HEADERS | headers)
            assert resp.status_code == 401, (case, resp.status_code)
        ok = await client.post(
            "/mcp", json=INIT, headers=MCP_HEADERS | {"authorization": f"Bearer {token}"}
        )
        assert ok.status_code == 200
        assert (await client.get("/healthz")).status_code == 200
    assert token_id
