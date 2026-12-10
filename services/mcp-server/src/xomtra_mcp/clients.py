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
  (E12, B-S10);
* registrations are capped (ADR 126 E, limits table; RM-043 PR 4b-2): at most 20 not
  yet used from one network (IPv4 /24, IPv6 /48) and 200 in all, where a full store
  frees the oldest registration without a sign-in; a registration without a sign-in is
  removed after 24 hours, with its mark (E13).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from collections.abc import Iterable
from typing import Any, Literal

from fastmcp.server.auth.oauth_proxy.models import ProxyDCRClient
from fastmcp.server.auth.redirect_validation import validate_redirect_uri
from key_value.aio.adapters.pydantic import PydanticAdapter
from key_value.aio.errors import DeserializationError
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import BaseModel

from xomtra_mcp.access import CALLBACK_MAX
from xomtra_mcp.audit import AuditRecord, AuditSink, clip_arguments
from xomtra_mcp.platforms import callback_platform
from xomtra_mcp.tokens import TrustedProxy, client_ip

log = logging.getLogger(__name__)

MAX_CALLBACKS = 5
# ADR 126 E, limits table (preliminary, checked on staging).
PER_NETWORK = 20
IN_ALL = 200
UNUSED_SECONDS = 24 * 3600
INDEX_KEY = "all"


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


def registration_network(address: str | None) -> str:
    """The network a registration is counted in: IPv4 /24, IPv6 /48."""
    if address is None:
        return "unknown"
    ip = ipaddress.ip_address(address)
    prefix = 24 if ip.version == 4 else 48
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))


class Registration(BaseModel):
    network: str
    registered_at: float
    signed_in: bool = False
    # The last sign-in (code exchange): its refresh token ends kept_seconds later.
    signed_in_at: float | None = None


class ClientIndex(BaseModel):
    """The registrations made under these rules since PR 4b-2, by client id."""

    clients: dict[str, Registration] = {}


class ClientRules:
    """Mixed into an ``OAuthProxy`` subclass before it: the methods call ``super()``."""

    _audit: AuditSink | None
    _upstream_client_id: str
    _client_store: Any
    _allowed_client_redirect_uris: list[str] | None

    _client_storage: Any
    _client_marks: PydanticAdapter[ClientMark] | None = None
    _client_index: PydanticAdapter[ClientIndex] | None = None
    _index_lock: asyncio.Lock | None = None
    # The proxy whose X-Forwarded-For gives the client address (XOMTRA_TRUSTED_PROXY).
    _client_proxy: TrustedProxy | None = None
    # How long a signed-in registration is kept after its last sign-in: the lifetime of
    # its refresh token (XOMTRA_SESSION_DAYS), after which it cannot be used any more.
    _kept_seconds: float = 30 * 86400

    def _index(self) -> PydanticAdapter[ClientIndex]:
        if self._client_index is None:
            self._client_index = PydanticAdapter[ClientIndex](
                key_value=self._client_storage,
                pydantic_model=ClientIndex,
                default_collection="xomtra-client-index",
                # An index that cannot be read refuses registrations (fail-closed), it is
                # never taken as empty and overwritten.
                raise_on_validation_error=True,
            )
        return self._client_index

    def _lock(self) -> asyncio.Lock:
        if self._index_lock is None:
            self._index_lock = asyncio.Lock()
        return self._index_lock

    async def _load_index(self) -> ClientIndex:
        index = await self._index().get(key=INDEX_KEY)
        return index or ClientIndex()

    def _ended(self, entry: Registration, now: float) -> str | None:
        """Why a registration ends now, or None."""
        if not entry.signed_in:
            return "unused_24h" if entry.registered_at < now - UNUSED_SECONDS else None
        last = entry.signed_in_at or entry.registered_at
        return "sign_in_expired" if last < now - self._kept_seconds else None

    def _prune(self, index: ClientIndex, now: float) -> list[tuple[str, str]]:
        """Takes out of the index the registrations without a sign-in older than 24 hours
        (E13) and the signed-in ones whose refresh token has ended; returns them with the
        reason, to be removed once the index is saved."""
        ended: list[tuple[str, str]] = []
        for client_id, entry in list(index.clients.items()):
            if (reason := self._ended(entry, now)) is not None:
                del index.clients[client_id]
                ended.append((client_id, reason))
        return ended

    async def _admit(self, client_id: str) -> None:
        """Counts a new registration in, or refuses it (ADR 126 E, limits table).

        The index is saved before any stored client is removed, also when the
        registration is refused, so a removal is done and audited once."""
        proxies = await self._client_proxy.addresses() if self._client_proxy else frozenset()
        network = registration_network(client_ip(proxies))
        now = time.time()
        stored_later = RegistrationError(
            "invalid_client_metadata", "The client could not be stored, try again later"
        )
        async with self._lock():
            try:
                index = await self._load_index()
            except Exception:
                raise stored_later from None
            removed = self._prune(index, now)
            refused: RegistrationError | None = None
            unused = [(e.registered_at, cid) for cid, e in index.clients.items() if not e.signed_in]
            mine = [u for u in unused if index.clients[u[1]].network == network]
            if len(mine) >= PER_NETWORK:
                # /register is called by the platform's servers, so one network is every
                # user of a platform: the oldest unused registration of that network is
                # freed, never the network refused (review of #301, M1).
                first = min(mine)
                unused.remove(first)
                del index.clients[first[1]]
                removed.append((first[1], "network_full"))
            while len(index.clients) >= IN_ALL:
                if not unused:
                    refused = RegistrationError(
                        "invalid_client_metadata", "Too many registrations, try again later"
                    )
                    break
                first = min(unused)
                unused.remove(first)
                del index.clients[first[1]]
                removed.append((first[1], "store_full"))
            if refused is None:
                index.clients[client_id] = Registration(network=network, registered_at=now)
            if removed or refused is None:
                try:
                    await self._index().put(key=INDEX_KEY, value=index)
                except Exception:
                    raise stored_later from None
            for gone, reason in removed:
                await self._remove_client(gone, reason)
            if refused is not None:
                raise refused

    async def _signed_in(self, client_id: str, *, refreshed: bool = False) -> None:
        """A registration that signed in stays (it no longer counts as unused) until its
        refresh token ends. A refresh only marks one whose sign-in was not recorded."""
        async with self._lock():
            index = await self._load_index()
            entry = index.clients.get(client_id)
            if entry is None or (refreshed and entry.signed_in):
                return
            entry.signed_in = True
            entry.signed_in_at = time.time()
            await self._index().put(key=INDEX_KEY, value=index)

    async def _adopt(self, client_id: str, mark: ClientMark) -> None:
        """A registration with a mark but no index entry was made before the caps (a
        release between 4a-3a and 4b-2): counted from its first use, as unused for a
        day. Registrations of that kind never used again are not counted until then."""
        async with self._lock():
            index = await self._load_index()
            if client_id in index.clients:
                return
            index.clients[client_id] = Registration(
                network="before-the-caps",
                # Counted from now as unused: a working connector refreshes its short access
                # tokens and is marked signed in by that (exchange_refresh_token); one that
                # is never used again ends a day later, like any other.
                registered_at=time.time(),
            )
            await self._index().put(key=INDEX_KEY, value=index)

    async def _forget(self, client_id: str) -> None:
        async with self._lock():
            index = await self._load_index()
            if index.clients.pop(client_id, None) is not None:
                await self._index().put(key=INDEX_KEY, value=index)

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
        # Counted before it is audited or stored: a refused registration leaves nothing.
        await self._admit(str(client_info.client_id))
        chosen = client_info.client_name
        client_info.client_name = callback_hosts(uris)
        # Audited before it is stored: a client that cannot be audited never exists.
        try:
            await self._audit_registration(self._audit, client_info, chosen, uris)
        except Exception:
            await self._forget(str(client_info.client_id))
            raise RegistrationError(
                "invalid_client_metadata", "The audit is unavailable, try again later"
            ) from None
        try:
            await super().register_client(client_info)  # type: ignore[misc]
        except Exception:
            await self._forget(str(client_info.client_id))
            raise
        try:
            await self._marks().put(
                key=str(client_info.client_id), value=ClientMark(registered_at=time.time())
            )
        except Exception:
            # Without its mark the client is no client (get_client): refused either way,
            # and not left in the store until its next use.
            await self._remove_client(str(client_info.client_id), "no_mark")
            await self._forget(str(client_info.client_id))
            raise RegistrationError(
                "invalid_client_metadata", "The client could not be stored, try again later"
            ) from None
        await self._still_admitted(str(client_info.client_id))

    async def _still_admitted(self, client_id: str) -> None:
        """A registration freed by another one (network_full, store_full) while it was
        audited and stored is taken out again: its removal is already audited, so it is
        deleted without a second record, and refused (N301-1)."""
        async with self._lock():
            try:
                admitted = client_id in (await self._load_index()).clients
            except Exception:
                admitted = False
            if admitted:
                return
            for delete in (self._client_store.delete, self._marks().delete):
                try:
                    await delete(key=client_id)
                except Exception as exc:
                    log.warning(
                        "could not delete freed client %s: %s", client_id, type(exc).__name__
                    )
        raise RegistrationError(
            "invalid_client_metadata", "Too many registrations, try again later"
        )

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
        if mark.registered_at < time.time() - UNUSED_SECONDS:
            try:
                index = await self._load_index()
            except Exception as exc:
                # An unreadable index only stops new registrations (_admit); clients
                # already stored keep working (review of #301 round 2, L4).
                log.warning("client index unreadable: %s", type(exc).__name__)
                index = None
            entry = index.clients.get(client_id) if index is not None else None
            if entry is not None and (reason := self._ended(entry, time.time())) is not None:
                # Unused for 24 hours (E13), or its refresh token has ended: removed, also
                # before the next registration.
                await self._forget(client_id)
                await self._remove_client(client_id, reason)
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
        try:
            await self._adopt(client_id, mark)
        except Exception as exc:  # counted at a later use; the client is valid either way
            log.warning("could not count client %s: %s", client_id, type(exc).__name__)
        # Only the callbacks of this registration (E4), never the global allowlist.
        client.allowed_redirect_uri_patterns = None
        client.allow_unregistered_redirect_uris = False
        # The consent page names the callback hosts, also for a client stored before the
        # upgrade with the name it chose (E12, N282-1).
        client.client_name = callback_hosts(uris)
        return client

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: Any
    ) -> OAuthToken:
        token: OAuthToken = await super().exchange_authorization_code(  # type: ignore[misc]
            client, authorization_code
        )
        try:
            await self._signed_in(str(client.client_id))
        except Exception as exc:
            log.warning(
                "could not record the sign-in of %s: %s", client.client_id, type(exc).__name__
            )
        return token

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: Any, scopes: list[str]
    ) -> OAuthToken:
        token: OAuthToken = await super().exchange_refresh_token(  # type: ignore[misc]
            client, refresh_token, scopes
        )
        try:
            # A sign-in that could not be recorded at the code exchange is recorded here,
            # so a working connector is not removed as unused (review of #301, L1).
            await self._signed_in(str(client.client_id), refreshed=True)
        except Exception as exc:
            log.warning(
                "could not record the refresh of %s: %s", client.client_id, type(exc).__name__
            )
        return token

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
