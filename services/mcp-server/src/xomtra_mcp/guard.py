"""Policy enforcement and audit for every MCP request (ADR 038, ADR 040).

``tools/list`` shows only the tools the caller's roles allow. ``tools/call`` checks the
tool, makes the caller's :class:`~xomtra_mcp.policy.Access` available to the data
layer, and writes one audit record per call, allowed or not.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Any

import anyio
import mcp.types as mt
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult

from xomtra_mcp.audit import AuditError, AuditRecord, AuditSink, clip_arguments
from xomtra_mcp.data import KNOWN_VIEWS, QueryFailed
from xomtra_mcp.identity import Identity, reset_caller, set_caller
from xomtra_mcp.policy import (
    Access,
    AccessDenied,
    Policy,
    reset_current_access,
    set_current_access,
)
from xomtra_mcp.reader_filter import CachedReaderFilter, Grants
from xomtra_mcp.sqlguard import SQLRejected

logger = logging.getLogger(__name__)

# Longest wait for one audit record; above two connection attempts of 5 s each.
AUDIT_WRITE_SECONDS = 15.0

# The role the database never changes (ADR 097).
ADMIN = "xomtra.Admin"
# The default role of a confirmed connector (ADR 126 O9).
READER = "xomtra.Reader"

# ADR 126 C (B-N3): what a caller without a role (a pending connector, an expired
# directory) learns at connect time instead of the server instructions.
NO_ROLE_INSTRUCTIONS = (
    "xomtra: this connection has no access yet. Call whoami: a new connector gets a "
    "pairing code to confirm in the xomtra admin, page AI assistants (My assistants)."
)


# Identity providers whose claims carry a role xomtra itself gave (ADR 126 A2); "dev"
# is XOMTRA_AUTH_MODE=none on loopback, with the roles of XOMTRA_DEV_ROLES.
TRUSTED_ROLE_IDPS = frozenset({"ha", "token", "dev"})


class _AuditedCall:
    """The audit record of one tool call and how it is stored."""

    def __init__(self, audit: AuditSink, record: AuditRecord) -> None:
        self.audit = audit
        self.record = record
        self.started = time.monotonic()

    async def finish(self) -> None:
        self.record.duration_ms = round((time.monotonic() - self.started) * 1000)
        try:
            # Shielded: a client that cancels while the record is written must not
            # prevent it (ADR 040: every call leaves a record). Bounded: a store that
            # hangs refuses the call like one that is down.
            with anyio.fail_after(AUDIT_WRITE_SECONDS, shield=True):
                await self.audit.write(self.record)
        except (AuditError, TimeoutError) as err:
            raise ToolError("Audit is unavailable, the call was refused") from err

    async def finish_cancelled(self, error: str) -> None:
        """The client gets no result, but the call is recorded like any other."""
        self.record.outcome, self.record.error = "error", error
        try:
            await self.finish()
        except Exception:  # whatever the store raises must not replace the cancellation
            logger.exception("A cancelled call was not stored in the audit")


class PolicyMiddleware(Middleware):
    def __init__(
        self,
        policy: Policy,
        audit: AuditSink,
        identity: Callable[[], Identity],
        reader_filter: CachedReaderFilter | None = None,
        entra_roles: Callable[[Identity], Awaitable[tuple[str, ...]]] | None = None,
    ) -> None:
        self.policy = policy
        self.audit = audit
        self.identity = identity
        self.reader_filter = reader_filter
        # Entra ID: the role comes from xomtra's database, not the token (ADR 097 B1).
        self.entra_roles = entra_roles

    def effective_policy(self, grants: Grants) -> Policy:
        """The policy file with the roles' settings from the admin GUI (ADR 097)."""
        policy = self.policy
        for role, setting in grants.items():
            policy = policy.with_grant(
                role,
                deny_entities=setting.deny,
                allow_entities=setting.allow,
                hide_attributes=setting.hide_attributes,
                views=setting.views,
                max_rows=setting.max_rows,
            )
        return policy

    async def _access(self) -> tuple[Identity, Access]:
        ident = self.identity()
        if ident.idp == "entra":
            roles = await self.entra_roles(ident) if self.entra_roles is not None else ()
            ident = replace(ident, roles=roles)
        elif ident.idp not in TRUSTED_ROLE_IDPS:
            # Roles only from xomtra's own claims (HA sign-in, personal tokens): any
            # other or missing identity provider gets none (fail-closed, N268-1).
            ident = replace(ident, roles=())
        grants: Grants = {}
        if self.reader_filter is not None and ident.roles:
            all_grants = await asyncio.to_thread(self.reader_filter.current)
            if all_grants is None and ADMIN not in ident.roles:
                # Settings not loaded yet: fail closed, the caller may only call whoami.
                return ident, Access(roles=ident.roles, known_views=KNOWN_VIEWS)
            # Admin is fixed (ADR 097): never changed from the database.
            grants = {
                r: g for r, g in (all_grants or {}).items() if r in ident.roles and r != ADMIN
            }
        return ident, self.effective_policy(grants).access_for(ident, KNOWN_VIEWS)

    async def on_initialize(
        self,
        context: MiddlewareContext[mt.InitializeRequest],
        call_next: CallNext[mt.InitializeRequest, mt.InitializeResult | None],
    ) -> mt.InitializeResult | None:
        """Server instructions (tools, where the guidelines are) only for a caller with a
        role; a caller without one sees only how to get access (ADR 126 C, B-N3)."""
        result = await call_next(context)
        if result is None:
            return None
        ident, _ = await self._access()
        if _one_role(ident):
            return result
        return result.model_copy(update={"instructions": NO_ROLE_INSTRUCTIONS})

    async def on_discover(
        self,
        context: MiddlewareContext[mt.DiscoverRequest],
        call_next: CallNext[mt.DiscoverRequest, mt.DiscoverResult | dict[str, Any]],
    ) -> mt.DiscoverResult | dict[str, Any]:
        """The same for the modern handshake (server/discover, N279-2)."""
        result = await call_next(context)
        ident, _ = await self._access()
        if _one_role(ident):
            return result
        if isinstance(result, dict):
            return {**result, "instructions": NO_ROLE_INSTRUCTIONS}
        return result.model_copy(update={"instructions": NO_ROLE_INSTRUCTIONS})

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        ident, access = await self._access()
        if ident.pairing_code is not None and not ident.roles:
            # A pending connector lists what a confirmed connector gets by default
            # (READER, ADR 126 O9): many clients keep the tool list of the first
            # connect and never ask again after the confirmation (step 0b, Grok).
            # Every call but whoami is still refused and audited in on_call_tool.
            shown = self.effective_policy({}).access_for(
                replace(ident, roles=(READER,)), KNOWN_VIEWS
            )
            return [t for t in tools if access.can_call(t.name) or shown.can_call(t.name)]
        return [t for t in tools if access.can_call(t.name)]

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        ident = self.identity()
        name = context.message.name
        call = _AuditedCall(
            self.audit,
            AuditRecord(
                tool=name,
                decision="allowed",
                outcome="ok",
                arguments=clip_arguments(context.message.arguments),
                subject=ident.subject,
                username=ident.username,
                client_id=_client_id(),
                idp=ident.idp,
                # Until the access check ends: only roles xomtra itself gave.
                roles=list(ident.roles) if ident.idp in TRUSTED_ROLE_IDPS else [],
            ),
        )
        record, finish = call.record, call.finish

        try:
            ident, access = await self._access()
        except asyncio.CancelledError:
            record.decision = "denied"
            await call.finish_cancelled("cancelled before the access check")
            raise
        except Exception as err:
            record.decision, record.outcome = "denied", "error"
            record.error = type(err).__name__
            await finish()
            raise
        record.roles = list(ident.roles)

        if not access.can_call(name):
            record.decision, record.outcome = "denied", "denied"
            record.error = "tool not permitted"
            await finish()
            raise ToolError(f"Access denied: your roles do not allow {name}")

        token = set_current_access(access)
        who = set_caller(ident)
        try:
            result = await call_next(context)
        except asyncio.CancelledError:
            # The client cancelled the call or closed the connection; the query may have
            # run.
            await call.finish_cancelled("cancelled")
            raise
        except Exception as err:
            # FastMCP wraps exceptions raised by a tool into ToolError (cause kept).
            cause = err.__cause__ if isinstance(err, ToolError) and err.__cause__ else err
            if isinstance(cause, AccessDenied):
                record.decision, record.outcome, record.error = "denied", "denied", str(cause)
                await finish()
                raise ToolError(f"Access denied: {cause}") from cause
            record.outcome = "error"
            if isinstance(cause, (SQLRejected, QueryFailed, ValueError, ToolError)):
                record.error = str(cause)[:500]
                await finish()
                raise ToolError(str(cause)) from cause
            record.error = type(cause).__name__
            await finish()
            raise
        finally:
            reset_current_access(token)
            reset_caller(who)
        record.row_count = _row_count(result)
        await finish()
        return result


def _one_role(ident: Identity) -> bool:
    """Whether the caller has the one role an access has; roles are never merged."""
    return len(set(ident.roles)) == 1


def _client_id() -> str | None:
    token = get_access_token()
    return token.client_id if token is not None else None


def _row_count(result: ToolResult) -> int | None:
    content: Any = result.structured_content
    if isinstance(content, dict):
        inner = content.get("result", content)
        if isinstance(inner, dict) and isinstance(inner.get("row_count"), int):
            return int(inner["row_count"])
    return None
