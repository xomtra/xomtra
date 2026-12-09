"""Rules for the OAuth clients of connectors (ADR 126 E; RM-043 PR 4a-2).

FastMCP's OAuthProxy checks a callback only against one global allowlist (B-V1) and
synthesizes a client for the upstream client id of clients that skip registration.
xomtra registers clients under its own rules instead:

* a callback is ``https`` or loopback ``http://127.0.0.1`` / ``http://[::1]`` (any
  port, RFC 8252), an exact URI without wildcard, fragment or user info, at most 2000
  characters; at most five per client (E11);
* an authorization uses only a callback of that client's own registration, also for a
  registration stored before the upgrade (E4);
* the upstream client id is never a client (no synthetic client, E5), and client ids
  that are URLs are never fetched (CIMD off, E6);
* the consent page names the hosts of the callbacks, never the ``client_name`` the
  client chose; the original name is only audited, before the client is stored
  (E12, B-S10).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from typing import Any, Literal

from fastmcp.server.auth.oauth_proxy.models import ProxyDCRClient
from fastmcp.server.auth.redirect_validation import validate_redirect_uri
from key_value.aio.adapters.pydantic import PydanticAdapter
from key_value.aio.errors import DeserializationError
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import BaseModel

from xomtra_mcp.access import CALLBACK_MAX
from xomtra_mcp.audit import AuditRecord, AuditSink, clip_arguments
from xomtra_mcp.platforms import callback_platform

log = logging.getLogger(__name__)

MAX_CALLBACKS = 5


def callback_refused(uri: str) -> str | None:
    """Why a callback cannot be registered, or None (ADR 126 E, E11)."""
    if len(uri) > CALLBACK_MAX:
        return "is too long"
    if "#" in uri or "*" in uri:
        return "has a fragment or a wildcard"
    if callback_platform(uri) is None:
        return "is no https or loopback (127.0.0.1, [::1]) callback"
    return None


def callback_hosts(uris: Iterable[str]) -> str:
    """The name the consent page shows: the hosts of the callbacks, in order."""
    hosts: list[str] = []
    for uri in uris:
        host = callback_platform(uri)
        if host is not None and host not in hosts:
            hosts.append(host)
    return ", ".join(hosts)


class ClientMark(BaseModel):
    """Marks a client registered under these rules; any other stored client is none."""

    registered_at: float


class ClientRules:
    """Mixed into an ``OAuthProxy`` subclass before it: the methods call ``super()``."""

    _audit: AuditSink | None
    _upstream_client_id: str
    _client_store: Any
    _allowed_client_redirect_uris: list[str] | None

    _client_storage: Any
    _client_marks: PydanticAdapter[ClientMark] | None = None

    def _marks(self) -> PydanticAdapter[ClientMark]:
        if self._client_marks is None:
            self._client_marks = PydanticAdapter[ClientMark](
                key_value=self._client_storage,
                pydantic_model=ClientMark,
                default_collection="xomtra-client-rules",
                raise_on_validation_error=True,
            )
        return self._client_marks

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris:
            raise RegistrationError("invalid_redirect_uri", "A client needs a callback")
        if len(uris) > MAX_CALLBACKS:
            raise RegistrationError(
                "invalid_redirect_uri", f"At most {MAX_CALLBACKS} callbacks per client"
            )
        for uri in uris:
            if (why := callback_refused(uri)) is not None:
                raise RegistrationError("invalid_redirect_uri", f"The callback {why}")
            # The installation's own allowlist, checked before the audit: a client
            # refused here is neither audited as registered nor stored.
            if not validate_redirect_uri(
                redirect_uri=uri, allowed_patterns=self._allowed_client_redirect_uris
            ):
                raise RegistrationError("invalid_redirect_uri", "The callback is not allowed")
        if self._audit is None:
            # Every registration is audited (ADR 040): without an audit, no client.
            raise RegistrationError("invalid_client_metadata", "The audit is unavailable")
        chosen = client_info.client_name
        client_info.client_name = callback_hosts(uris)
        # Audited before it is stored: a client that cannot be audited never exists.
        try:
            await self._audit_registration(self._audit, client_info, chosen, uris)
        except Exception:
            raise RegistrationError(
                "invalid_client_metadata", "The audit is unavailable, try again later"
            ) from None
        await super().register_client(client_info)  # type: ignore[misc]
        try:
            await self._marks().put(
                key=str(client_info.client_id), value=ClientMark(registered_at=time.time())
            )
        except Exception:
            # Without its mark the client is no client (get_client): refused either way,
            # and not left in the store until its next use.
            await self._remove_client(str(client_info.client_id), "no_mark")
            raise RegistrationError(
                "invalid_client_metadata", "The client could not be stored, try again later"
            ) from None

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if client_id == self._upstream_client_id:
            return None  # no synthetic client (E5)
        try:
            mark = await self._marks().get(key=client_id)
        except DeserializationError:
            mark = None  # a corrupt mark is no mark: refused and removed, not a 500
        # Any other error (the store is down) propagates: refused now, never deleted (N285-1).
        if mark is None:
            # Registered before these rules (or not by them): removed, it registers again
            # (ADR 126: registrations from before the upgrade are deleted).
            # Only a stored client is removed and audited: an unknown id writes nothing.
            if await self._client_store.get(key=client_id) is not None:
                await self._remove_client(client_id, "registered_before_the_rules")
            return None
        client = await super().get_client(client_id)  # type: ignore[misc]
        # CIMD is off (E6): only clients this server registered itself.
        if not isinstance(client, ProxyDCRClient) or client.cimd_document is not None:
            return None
        # A registration from before the upgrade with a callback these rules refuse
        # (http://localhost, a custom scheme, more than five) registers again.
        uris = [str(u) for u in client.redirect_uris or []]
        if not uris or len(uris) > MAX_CALLBACKS or any(map(callback_refused, uris)):
            return None
        # Only the callbacks of this registration (E4), never the global allowlist.
        client.allowed_redirect_uri_patterns = None
        client.allow_unregistered_redirect_uris = False
        # The consent page names the callback hosts, also for a client stored before the
        # upgrade with the name it chose (E12, N282-1).
        client.client_name = callback_hosts(uris)
        return client

    async def _remove_client(self, client_id: str, reason: str) -> None:
        """Delete a stored client and audit it; a failure is logged, never raised, as the
        client is refused either way."""
        outcome: Literal["ok", "error"] = "ok"
        try:
            await self._client_store.delete(key=client_id)
        except Exception as exc:
            outcome = "error"
            log.warning("could not remove client %s: %s", client_id, type(exc).__name__)
        try:
            await self._marks().delete(key=client_id)
        except Exception as exc:
            log.warning("could not remove the mark of %s: %s", client_id, type(exc).__name__)
        if self._audit is None:
            return
        try:
            await self._audit.write(
                AuditRecord(
                    tool="connector:register_removed",
                    decision="denied",
                    outcome=outcome,
                    arguments={"reason": reason},
                    client_id=client_id,
                )
            )
        except Exception as exc:
            log.warning("could not audit removal of %s: %s", client_id, type(exc).__name__)

    @staticmethod
    async def _audit_registration(
        audit: AuditSink, client: OAuthClientInformationFull, chosen: str | None, uris: list[str]
    ) -> None:
        arguments: dict[str, Any] = {
            "client_id": client.client_id,
            "client_name": chosen,
            "callbacks": uris,
        }
        await audit.write(
            AuditRecord(
                tool="connector:register",
                decision="allowed",
                outcome="ok",
                arguments=clip_arguments(arguments),
                client_id=client.client_id,
            )
        )
