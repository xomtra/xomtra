"""Sign-in with a Home Assistant account (ADR 053).

Home Assistant has an IndieAuth-style authorization code flow: the client is not
registered, its ``client_id`` is a URL and the ``redirect_uri`` must be on the same host.
There is no ID token, so the identity comes from the WebSocket command
``auth/current_user`` called with the user's access token. HA tokens carry all rights of
the user (no scopes): xomtra uses them only for that call.

* MCP (``XOMTRA_AUTH_MODE=ha``, public access): :class:`HomeAssistantProvider`, a FastMCP
  ``OAuthProxy`` with HA upstream, and :class:`HomeAssistantTokenVerifier`.
* Admin GUI: :class:`HomeAssistantLogin` (code -> token -> user -> token revoked).

Roles: HA administrators (and the owner) get the admin role. Other HA users get the role
an admin gave them on the admin page Users (ADR 081), else the user role of
``XOMTRA_HA_ROLE_MAP`` (default: none). An optional allow-list limits who may sign in at
all. For the Claude connector xomtra also requires two-factor authentication in HA
(``XOMTRA_HA_REQUIRE_MFA``) and ends a sign-in after ``XOMTRA_SESSION_DAYS`` (ADR 081).

No HA token of a user stays in xomtra (ADR 081): right after the sign-in of the
connector xomtra records a session (:mod:`xomtra_mcp.access`) and revokes the user's HA
token, like the admin GUI does. Later requests are checked against that session, the
access list and HA's user directory as the admin GUI last recorded it (ADR 098: the MCP
server, the service exposed to the internet, holds no HA token; when xomtra's own HA
connection may list users, removed or deactivated users and changed admin rights take
effect within minutes).

Claude's access tokens are short (``XOMTRA_ACCESS_TOKEN_MINUTES``, ADR 098). Their
refresh is checked against the session only: the HA token behind it was revoked at the
sign-in, so nothing is refreshed at HA (:class:`_SessionRefreshClient`).
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hmac
import json
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import urlencode

import httpx2
from fastmcp.server.auth import TokenVerificationError, TokenVerifier
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.oauth_proxy.upstream import OAuthError
from mcp.server.auth.provider import AuthorizationCode, RefreshToken, TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from hacore import HAClient
from hacore.data_account import data_connection
from hacore.errors import HAAuthError, HAError
from xomtra_mcp.access import (
    CALLBACK_MAX,
    DEFAULT_SESSION_DAYS,
    PENDING_HOURS,
    AccessStore,
    AccessStoreError,
    SessionAccess,
    SessionInfo,
    pairing_code,
    pairing_hash,
)
from xomtra_mcp.audit import AuditError, AuditRecord, AuditSink
from xomtra_mcp.clients import ClientRules
from xomtra_mcp.platforms import callback_platform
from xomtra_mcp.tokens import PREFIX as PERSONAL_PREFIX
from xomtra_mcp.tokens import TrustedProxy

logger = logging.getLogger(__name__)

IDP = "ha"
# Only Home Assistant administrators by default; other users get their role on the admin
# page Users (ADR 126: the map allows no other value, a start error otherwise).
DEFAULT_ROLE_MAP = "admin=xomtra.Admin,user="
USER_CACHE_SECONDS = 60
# Lifetime of the access tokens xomtra issues to Claude (ADR 098); refreshed against the
# session, which lasts XOMTRA_SESSION_DAYS.
DEFAULT_ACCESS_TOKEN_MINUTES = 60


class LoginError(Exception):
    """Sign-in failed; the message is safe to show."""


@dataclass(frozen=True, slots=True)
class RoleMap:
    """xomtra role of HA administrators (incl. the owner) and of other HA users.

    ``None`` refuses that kind of user (e.g. ``user=`` lets only administrators in).
    """

    admin: str | None = "xomtra.Admin"
    user: str | None = None

    @classmethod
    def parse(cls, text: str) -> RoleMap:
        values: dict[str, str | None] = {}
        for item in text.split(","):
            if not item.strip():
                continue
            key, sep, role = item.partition("=")
            key = key.strip().lower()
            if not sep or key not in {"admin", "user"}:
                raise ValueError(
                    f"XOMTRA_HA_ROLE_MAP: expected admin=<role>,user=<role>, got {item!r}"
                )
            values[key] = role.strip() or None
        # ADR 126 A: HA administrators are xomtra.Admin or refused; every other role is
        # given on the page Users only (no default role for other HA users).
        if values.get("admin") not in (None, "xomtra.Admin") or values.get("user"):
            raise ValueError(
                "XOMTRA_HA_ROLE_MAP: only admin=xomtra.Admin (or admin= to refuse HA "
                "administrators) and user= (empty) are allowed; other roles are given on "
                "the page Users"
            )
        return cls(admin=values.get("admin"), user=values.get("user"))


#: What to do when XOMTRA_HA_REQUIRE_MFA refuses a sign-in (ADR 115): both ways out.
NO_TWO_FACTOR_HINT = (
    "Either turn on two-factor authentication in the Home Assistant profile "
    "(Security, Multi-factor authentication modules) and sign in again, or have the "
    "administrator of xomtra set XOMTRA_HA_REQUIRE_MFA=false, which is a security risk: "
    "a password alone then signs in (see the installation guide)."
)


@dataclass(frozen=True, slots=True)
class HAUser:
    id: str
    name: str
    is_owner: bool
    is_admin: bool
    # At least one multi-factor module (e.g. TOTP) is enabled for the user.
    mfa: bool = False

    @classmethod
    def from_reply(cls, reply: dict[str, Any]) -> HAUser:
        modules = reply.get("mfa_modules")
        return cls(
            id=str(reply["id"]),
            name=str(reply.get("name") or ""),
            is_owner=bool(reply.get("is_owner")),
            is_admin=bool(reply.get("is_admin")),
            mfa=isinstance(modules, list)
            and any(isinstance(m, dict) and m.get("enabled") is True for m in modules),
        )

    @property
    def admin(self) -> bool:
        return self.is_admin or self.is_owner

    def claims(self, roles: list[str]) -> dict[str, Any]:
        return {
            "sub": self.id,
            "name": self.name,
            "preferred_username": self.name,
            "roles": roles,
            "idp": IDP,
        }


def roles_for(
    user: HAUser,
    role_map: RoleMap,
    allowed: list[str] | None = None,
    listed: str | None = None,
) -> list[str]:
    """xomtra roles of an HA user; empty = the user may not sign in.

    ``listed`` is the role from the access list of the admin GUI (ADR 081); it applies
    to users who are not HA administrators and takes precedence over ``role_map.user``.
    """
    if allowed and user.id not in set(allowed):
        # By id only: names in Home Assistant are not unique (ADR 098 N7).
        return []
    role = role_map.admin if user.admin else (listed or role_map.user)
    return [role] if role else []


def session_id(access_token: str) -> str | None:
    """Id of the HA refresh token behind an HA access token (its ``iss`` claim).

    Not a verification: the token is checked by HA (``auth/current_user``) before this
    value is used.
    """
    parts = access_token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, TypeError):
        return None
    iss = payload.get("iss") if isinstance(payload, dict) else None
    return iss if isinstance(iss, str) and 0 < len(iss) <= 128 else None


class RefusedError(Exception):
    """The HA user may not use xomtra now; the message is safe to show."""


async def delete_ha_session(ha_url: str, access_token: str, refresh_token_id: str) -> None:
    """Delete the HA refresh token (the whole HA session) as its own user; best effort."""
    try:
        async with HAClient(ha_url, access_token, timeout=10) as ha:
            await ha.delete_refresh_token(refresh_token_id)
    except (HAError, TimeoutError):
        logger.warning("Could not delete the Home Assistant session of a closed sign-in")


async def revoke_ha_refresh_token(ha_url: str, refresh_token: str) -> bool:
    """Revoke an HA refresh token (and its access tokens) at ``/auth/revoke``."""
    try:
        async with httpx2.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{ha_url.rstrip('/')}/auth/revoke", data={"token": refresh_token}
            )
    except httpx2.HTTPError:
        return False
    return resp.status_code == 200


@dataclass(frozen=True, slots=True)
class DirectoryUser:
    id: str
    name: str
    is_active: bool
    is_admin: bool


class HAUserDirectory:
    """HA's users as xomtra's own HA connection sees them (``config/auth/list``).

    Only the add-on's connection through the Supervisor may list them (ADR 126 D: any
    other account of xomtra has no administrator rights); otherwise (or with HA
    unreachable) :meth:`users` returns None and the state recorded at the sign-in applies.
    """

    def __init__(
        self,
        connection: Callable[[], Awaitable[tuple[str, str] | None]],
        cache_seconds: int = 300,
    ) -> None:
        self._connection = connection
        self.cache_seconds = cache_seconds
        self._cached: tuple[float, dict[str, DirectoryUser] | None] | None = None

    async def users(self) -> dict[str, DirectoryUser] | None:
        now = time.monotonic()
        if self._cached and self._cached[0] > now:
            return self._cached[1]
        result: dict[str, DirectoryUser] | None = None
        conn = await self._connection()
        if conn is not None:
            result = await list_ha_users(conn[0], conn[1], open_with=data_connection)
        self._cached = (now + self.cache_seconds, result)
        return result


async def list_ha_users(
    ha_url: str,
    access_token: str,
    *,
    open_with: Callable[..., AbstractAsyncContextManager[HAClient]] | None = None,
) -> dict[str, DirectoryUser] | None:
    """HA's users (``config/auth/list``, administrators only); None if HA refuses, or
    if any entry is malformed: a partial list would renew the directory's age and
    deactivate the users it dropped (ADR 126 O13, review of #268). ``open_with``: how to
    connect with xomtra's own token (the sign-in uses the administrator's)."""
    try:
        async with (open_with or HAClient)(ha_url, access_token, timeout=10) as ha:
            reply = await ha.send_command("config/auth/list")
        if not _well_formed(reply):
            logger.warning("Home Assistant listed its users in an unexpected form; ignored")
            return None
        return {
            str(u["id"]): DirectoryUser(
                id=str(u["id"]),
                name=str(u.get("name") or ""),
                is_active=bool(u.get("is_active", True)),
                is_admin=bool(u.get("is_owner")) or "system-admin" in (u.get("group_ids") or []),
            )
            for u in reply
            if isinstance(u, dict) and "id" in u
        }
    except (HAError, TimeoutError, OSError, TypeError, KeyError):
        logger.info("Home Assistant users could not be listed; using the sign-in state")
        return None


def _well_formed(reply: Any) -> bool:
    return (
        isinstance(reply, list)
        and bool(reply)
        and all(
            isinstance(u, dict)
            and isinstance(u.get("id"), str)
            and bool(u["id"])
            and isinstance(u.get("is_active", True), bool)
            and isinstance(u.get("is_owner", False), bool)
            and isinstance(u.get("group_ids", []), list)
            for u in reply
        )
    )


async def fetch_current_user(ha_url: str, access_token: str) -> HAUser:
    """Identity behind an HA access token. Raises HAAuthError if HA rejects it."""
    async with HAClient(ha_url, access_token, timeout=10) as ha:
        reply = await ha.send_command("auth/current_user")
    return HAUser.from_reply(reply)


class HomeAssistantTokenVerifier(TokenVerifier):
    """Checks an HA access token with ``auth/current_user`` (cached) and maps roles."""

    def __init__(
        self,
        *,
        ha_url: str,
        role_map: RoleMap,
        allowed_users: list[str] | None = None,
        cache_seconds: int = USER_CACHE_SECONDS,
        store: AccessStore | None = None,
        require_mfa: bool = False,
        session_days: int = DEFAULT_SESSION_DAYS,
        audit: AuditSink | None = None,
        pairing_key: bytes | None = None,
    ) -> None:
        super().__init__()
        self.audit = audit
        # ADR 126 C: the key the pairing codes of connectors are derived with (from the
        # provider's JWT key, the same in every worker and after a restart).
        if store is not None and not pairing_key:
            # One key for every worker and restart, or a code shown by one process would
            # not match the hash another recorded (review of #279).
            raise ValueError("Recorded sessions need the key of the pairing codes")
        self.pairing_key = pairing_key or b""
        self._ended: set[str] = set()
        self.ha_url = ha_url
        self.role_map = role_map
        self.allowed_users = allowed_users or []
        self.cache_seconds = cache_seconds
        self.store = store
        self.require_mfa = require_mfa
        self.session_days = session_days
        self._cache: dict[str, tuple[float, AccessToken | None]] = {}
        self._expire_after = 0.0
        # Connectors ended but not yet audited: audited with the next call (ADR 040).
        self._expired_unaudited = 0

    async def expire_pending(self) -> None:
        """Ends connectors pending longer than an hour (ADR 126 E, migration 0015), at most
        once a minute; a failure is logged and tried again a minute later."""
        now = time.monotonic()
        if self.store is None or self._expire_after > now:
            return
        self._expire_after = now + 60
        try:
            ended = await asyncio.to_thread(self.store.pending_expire)
        except AccessStoreError as err:
            logger.warning("Pending connectors could not be ended: %s", type(err).__name__)
            ended = 0
        # The function is idempotent, so a lost audit would never be written again: the
        # count waits for the next minute's call.
        count = self._expired_unaudited + ended
        if not count or self.audit is None:
            return
        try:
            await self.audit.write(
                AuditRecord(
                    tool="connector:pending_expired",
                    decision="denied",
                    outcome="ok",
                    arguments={"count": count},
                )
            )
            self._expired_unaudited = 0
        except Exception:  # any failure: audited with the next call
            self._expired_unaudited = count
            logger.warning("The end of %d pending connectors is not audited yet", count)

    async def user_claims(self, token: str) -> dict[str, Any] | None:
        """Claims of the token's user, or None if the session, HA or the user refuse.

        With a store, a token whose sign-in has a session is checked against the session
        only (its HA token was revoked at the sign-in); otherwise HA checks the token.
        """
        await self.expire_pending()
        try:
            sid = session_id(token) if self.store is not None else None
            state = await self._store_call(self._check, sid) if sid else None
            if state is not None:
                try:
                    return await self.session_claims(state)
                except RefusedError as why:
                    await self._session_ended(state, str(why))
                    raise
            return await self.checked_claims(token)
        except RefusedError as why:
            logger.info("Home Assistant sign-in refused: %s", why)
            return None

    async def _session_ended(self, state: SessionAccess, reason: str) -> None:
        """Audit a refused connector session once per reason (per server process)."""
        row = state.session
        key = f"{row.id}|{reason}"
        if self.audit is None or key in self._ended:
            return
        self._ended.add(key)
        record = AuditRecord(
            tool="connector:session_refused",
            decision="denied",
            outcome="denied",
            arguments={"session": row.id},
            subject=row.subject,
            username=row.name,
            idp=IDP,
            error=reason,
        )
        try:
            await self.audit.write(record)
        except AuditError:
            logger.warning("Could not audit a refused connector session")

    def _check(self, sid: str) -> SessionAccess | None:
        assert self.store is not None  # noqa: S101 - only called with a store
        return self.store.session_check(sid)

    async def session_claims(self, state: SessionAccess) -> dict[str, Any]:
        """Claims of a recorded session; raises :class:`RefusedError` if it may not go on."""
        row = state.session
        if not row.active():
            raise RefusedError("This sign-in has ended (disconnected or expired): connect again")
        if not state.is_active:
            raise RefusedError("The Home Assistant user was removed or deactivated")
        if row.state == "pending":
            return self._pending_claims(row)
        user = HAUser(row.subject, row.name or "", is_owner=False, is_admin=state.is_admin)
        # The map and the allowed users may refuse; the role itself is the session's
        # effective role (ADR 126 C: owner, stored role, state, directory deadlines).
        allowed = roles_for(user, self.role_map, self.allowed_users, state.role)
        roles = [state.effective_role] if allowed and state.effective_role else []
        if not roles:
            raise RefusedError(f"Home Assistant user {user.name or user.id} has no access")
        claims = user.claims(roles)
        claims["sid"] = row.id
        claims["session_expires_at"] = row.expires_at.astimezone(UTC).isoformat()
        return claims

    def _pending_claims(self, row: SessionInfo) -> dict[str, Any]:
        """A pending connector (ADR 126 C, B-N3): no role, no name, only its pairing
        code; it ends unconfirmed after an hour."""
        if row.created_at < datetime.now(UTC) - PENDING_HOURS:
            raise RefusedError("This connector was not confirmed within an hour: connect again")
        return {
            "sub": row.subject,
            "roles": [],
            "idp": IDP,
            "sid": row.id,
            "session_expires_at": row.expires_at.astimezone(UTC).isoformat(),
            "pairing_code": pairing_code(self.pairing_key, row.id),
        }

    async def checked_claims(self, token: str) -> dict[str, Any]:
        """Claims of the token's user; raises :class:`RefusedError` with the reason."""
        try:
            user = await fetch_current_user(self.ha_url, token)
        except HAAuthError as err:
            raise RefusedError("Home Assistant did not accept the sign-in") from err
        except HAError as err:
            # HA unreachable: not a verdict on the token.
            raise TokenVerificationError("Home Assistant is not reachable") from err
        listed = await self._store_call(self._seen, user)
        roles = roles_for(user, self.role_map, self.allowed_users, listed)
        if not roles:
            raise RefusedError(
                f"Home Assistant user {user.name or user.id} has no access to xomtra yet: "
                "an administrator gives access on the admin page Users"
            )
        if self.require_mfa and not user.mfa:
            raise RefusedError(
                f"Home Assistant user {user.name or user.id} has no two-factor "
                f"authentication. {NO_TWO_FACTOR_HINT}"
            )
        claims = user.claims(roles)
        sid = session_id(token) if self.store is not None else None
        if sid is not None:
            # A connector is recorded only at its sign-in, with the callback it used
            # (ADR 126 C, B-S11) and the hash of its pairing code.
            callback = _CALLBACK.get()
            if callback is None:
                raise RefusedError("This sign-in was not recorded: connect again")
            if callback_platform(callback) is None or len(callback) > CALLBACK_MAX:
                raise RefusedError("A connector needs an https or loopback callback")
            code = pairing_code(self.pairing_key, sid)
            row = await self._store_call(
                functools.partial(
                    self.store.session_touch,  # type: ignore[union-attr]
                    callback=callback,
                    pairing=pairing_hash(sid, code),
                ),
                sid,
                IDP,
                user.id,
                user.name,
                self.session_days,
            )
            if not row.active():
                await delete_ha_session(self.ha_url, token, sid)
                raise RefusedError(
                    "This sign-in has ended (disconnected or expired): connect again"
                )
            # ADR 126 C: the role of the sign-in is the session's effective role, as on
            # every request after it (review of #264, N264-2).
            state = await self._store_call(self.store.session_check, sid)  # type: ignore[union-attr]
            if state is None:
                raise RefusedError("This sign-in was not recorded: connect again")
            return await self.session_claims(state)
        return claims

    def _seen(self, user: HAUser) -> str | None:
        assert self.store is not None  # noqa: S101 - only called with a store
        return self.store.ha_user_seen_connector(user.id, user.name, user.admin)

    async def _store_call(self, fn: Any, *args: Any) -> Any:
        if self.store is None:
            return None
        try:
            return await asyncio.to_thread(fn, *args)
        except AccessStoreError as err:
            raise TokenVerificationError("The access store is unavailable") from err

    async def verify_token(self, token: str) -> AccessToken | None:
        now = time.monotonic()
        cached = self._cache.get(token)
        if cached and cached[0] > now:
            return cached[1]
        claims = await self.user_claims(token)
        result = (
            None
            if claims is None
            else AccessToken(
                token=token,
                client_id=f"ha:{claims['sub']}",
                scopes=[],
                expires_at=None,
                subject=claims["sub"],
                claims=claims,
            )
        )
        if len(self._cache) > 1000:
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
        self._cache[token] = (now + self.cache_seconds, result)
        return result


class HomeAssistantProvider(ClientRules, OAuthProxy):
    """OAuth proxy for Claude with Home Assistant as the upstream identity provider.

    HA is a public client without secret, PKCE or resource indicators. Claude registers
    with xomtra (DCR, limited to Claude's redirect URIs) and gets xomtra's own tokens;
    the HA tokens stay encrypted in the proxy's storage.
    """

    def __init__(
        self,
        *,
        base_url: str,
        ha_url: str,
        ha_auth_url: str,
        jwt_signing_key: str,
        role_map: RoleMap,
        allowed_users: list[str] | None = None,
        allowed_client_redirect_uris: list[str] | None = None,
        store: AccessStore | None = None,
        require_mfa: bool = True,
        session_days: int = DEFAULT_SESSION_DAYS,
        access_token_minutes: int = DEFAULT_ACCESS_TOKEN_MINUTES,
        audit: AuditSink | None = None,
        tokens: TokenVerifier | None = None,
        trusted_proxy: str | None = None,
    ) -> None:
        base = base_url.rstrip("/")
        # ADR 126 E: registrations count per client network (the address as for tokens).
        self._client_proxy = TrustedProxy(trusted_proxy)
        self._kept_seconds = session_days * 86400
        # ADR 126 (O16): personal tokens (xmt_…) also on /mcp of the public mode.
        self._tokens = tokens
        self._ha_url = ha_url
        self._audit = audit
        self._revoke_after_sign_in = store is not None
        self._verifier = HomeAssistantTokenVerifier(
            ha_url=ha_url,
            role_map=role_map,
            allowed_users=allowed_users,
            store=store,
            require_mfa=require_mfa,
            session_days=session_days,
            audit=audit,
            pairing_key=_pairing_key(jwt_signing_key),
        )
        super().__init__(
            upstream_authorization_endpoint=f"{ha_auth_url.rstrip('/')}/auth/authorize",
            upstream_token_endpoint=f"{ha_url.rstrip('/')}/auth/token",
            upstream_client_id=f"{base}/",
            upstream_client_secret=None,
            token_endpoint_auth_method="none",  # noqa: S106 - public client, no secret
            token_verifier=self._verifier,
            base_url=base,
            forward_pkce=False,
            forward_resource=False,
            jwt_signing_key=jwt_signing_key,
            allowed_client_redirect_uris=allowed_client_redirect_uris,
            # HA sends no refresh_expires_in: Claude's refresh token lives as long as the
            # session (ADR 081), fixed from the sign-in. Its access tokens are short
            # (ADR 098); the HA token is revoked at the sign-in, so a refresh is checked
            # against the session instead of HA (exchange_refresh_token).
            fallback_refresh_token_expiry_seconds=session_days * 86400,
            fastmcp_access_token_expiry_seconds=(
                access_token_minutes * 60 if store is not None else None
            ),
            # The consent screen stays on (ADR 098): it names the client before the
            # redirect to HA's sign-in page, against links that connect someone else's
            # Claude account.
            require_authorization_consent=True,
            # ADR 126 E (E6): a client id that is a URL is never fetched.
            enable_cimd=False,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        # ADR 126 (O16, E15): the shape of the token decides; a personal token is checked
        # only against xomtra's token store, never as a JWT of the connector.
        if token.startswith(PERSONAL_PREFIX):
            return await self._tokens.verify_token(token) if self._tokens else None
        return cast("AccessToken | None", await super().load_access_token(token))

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # ADR 126 C: the platform of a connector is the host of the callback used at
        # this sign-in; the session is recorded with it (checked_claims).
        reset = _CALLBACK.set(str(authorization_code.redirect_uri or "") or None)
        try:
            return await super().exchange_authorization_code(client, authorization_code)
        finally:
            _CALLBACK.reset(reset)

    def _create_upstream_oauth_client(self) -> Any:
        client = super()._create_upstream_oauth_client()
        return _SessionRefreshClient(client) if self._revoke_after_sign_in else client

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        # ADR 098: the HA token of the sign-in was revoked, so the "upstream refresh"
        # returns the stored (revoked) HA access token, whose id names the session;
        # _extract_upstream_claims then checks that session instead of HA.
        reset = _REFRESHING.set(await self._stored_ha_access_token(refresh_token.token))
        try:
            return await super().exchange_refresh_token(client, refresh_token, scopes)
        finally:
            _REFRESHING.reset(reset)

    async def _end_grant_on_refresh_reuse(
        self, client: OAuthClientInformationFull, token_hash: str
    ) -> None:
        # FastMCP only logs it when a refresh token used twice ends the sign-in. Read the
        # stored tokens first: they name the session and are deleted with the grant.
        rotated = tokens = None
        try:
            rotated = await self._rotated_refresh_store.get(key=token_hash)
            if rotated is not None and rotated.client_id == client.client_id:
                tokens = await self._upstream_token_store.get(key=rotated.upstream_token_id)
        except Exception:  # these reads serve only the record: FastMCP still ends the grant
            logger.warning("The sign-in of a reused refresh token could not be read")
        await super()._end_grant_on_refresh_reuse(client, token_hash)
        if rotated is None or tokens is None:
            return  # another client's token, or the grant had ended before
        try:
            if await self._ended_grant_store.get(key=rotated.upstream_token_id) is not None:
                await self._audit_refresh_reuse(client, tokens.access_token)
        except Exception:  # the grant has ended; a lost record must not turn it into an error
            logger.warning("The end of a sign-in after a reused refresh token is not audited")

    async def _audit_refresh_reuse(
        self, client: OAuthClientInformationFull, access_token: str
    ) -> None:
        if self._audit is None:
            return
        sid, row = session_id(access_token), None
        if sid is not None and self._revoke_after_sign_in:
            try:
                state = await asyncio.to_thread(self._verifier._check, sid)
                row = state.session if state is not None else None
            except Exception:  # the record is written also without the user
                logger.warning("The user of a reused refresh token could not be read")
        await self._audit.write(
            AuditRecord(
                tool="connector:refresh_reused",
                decision="denied",
                outcome="denied",
                arguments={"session": sid},
                subject=row.subject if row is not None else None,
                username=row.name if row is not None else None,
                client_id=client.client_id,
                idp=IDP,
                error="A refresh token was used again, possibly stolen: the sign-in has ended",
            )
        )

    async def _stored_ha_access_token(self, refresh_token: str) -> str | None:
        """The HA access token stored with a FastMCP refresh token, or None."""
        try:
            payload = self.jwt_issuer.verify_token(
                refresh_token,
                expected_token_use="refresh",  # noqa: S106 - a token type, no secret
            )
            mapping = await self._jti_mapping_store.get(key=payload["jti"])
            if mapping is None:
                return None
            tokens = await self._upstream_token_store.get(key=mapping.upstream_token_id)
        except Exception:  # FastMCP rejects the token itself right after
            return None
        return tokens.access_token if tokens is not None else None

    async def _extract_upstream_claims(self, idp_tokens: dict[str, Any]) -> dict[str, Any] | None:
        # Called when Claude exchanges its code: refuse users without a role here, so the
        # connector reports a failed sign-in instead of looping on 401. Also called on a
        # refresh: then the session of that sign-in decides (ADR 098).
        token = str(idp_tokens.get("access_token", ""))
        if self._revoke_after_sign_in and (state := await self._session_of(token)) is not None:
            try:
                return await self._verifier.session_claims(state)
            except RefusedError as why:
                await self._verifier._session_ended(state, str(why))
                raise TokenError("invalid_grant", str(why)) from None
        claims: dict[str, Any] | None = None
        reason: str | None = None
        try:
            claims = await self._verifier.checked_claims(token)
        except RefusedError as why:
            logger.info("Home Assistant sign-in refused: %s", why)
            reason = str(why)
        revoked = await self._drop_ha_token(idp_tokens)
        try:
            await self._audit_sign_in(claims, reason, revoked)
        except AuditError:
            # Every sign-in is audited (ADR 040): without the audit, no sign-in.
            reason = reason or "The audit is unavailable"
            claims = None
        if claims is not None:
            return claims
        # Raised outside the handler: TokenError is frozen and cannot take a __cause__.
        raise TokenError("invalid_grant", reason or "Sign-in refused")

    async def _session_of(self, token: str) -> SessionAccess | None:
        """The recorded session of a sign-in's HA token (a refresh), None at a sign-in."""
        sid = session_id(token)
        if sid is None:
            return None
        try:
            return await asyncio.to_thread(self._verifier._check, sid)
        except AccessStoreError:
            raise TokenError("invalid_grant", "The access store is unavailable") from None

    async def _drop_ha_token(self, idp_tokens: dict[str, Any]) -> bool | None:
        """ADR 081: keep no HA token of the user once the sign-in is checked.

        True/False: revoked or not; None: nothing to revoke (no store or no token).
        """
        refresh = idp_tokens.get("refresh_token")
        if not self._revoke_after_sign_in or not isinstance(refresh, str):
            return None
        if await revoke_ha_refresh_token(self._ha_url, refresh):
            return True
        logger.warning("Could not revoke the Home Assistant token of a connector sign-in")
        return False

    async def _audit_sign_in(
        self, claims: dict[str, Any] | None, reason: str | None, revoked: bool | None
    ) -> None:
        if self._audit is None:
            return
        arguments: dict[str, Any] = {"ha_token_revoked": revoked}
        if claims and claims.get("sid"):
            arguments["session"] = claims["sid"]
            arguments["ends"] = claims.get("session_expires_at")
        if claims and claims.get("pairing_code"):
            # ADR 126 C: a new connector is recorded pending, from the platform of its
            # callback; the pairing code itself is never audited.
            arguments["pending"] = True
            arguments["platform"] = callback_platform(_CALLBACK.get())
        await self._audit.write(
            AuditRecord(
                tool="connector:sign_in",
                decision="allowed" if claims else "denied",
                outcome="ok" if claims else "denied",
                arguments=arguments,
                subject=(claims or {}).get("sub"),
                username=(claims or {}).get("name"),
                roles=list((claims or {}).get("roles") or []),
                idp=IDP,
                error=reason,
            )
        )


def _pairing_key(jwt_signing_key: str) -> bytes:
    """The key of the pairing codes, derived from the JWT signing key (one per
    installation, the same in every worker) but separate from it (review of #279)."""
    if not jwt_signing_key:
        # A constant key would make every code follow from its public session id.
        raise ValueError("Pairing codes need the JWT signing key")
    return hmac.digest(jwt_signing_key.encode(), b"xomtra-pairing-key", "sha256")


# The callback of the authorization code being exchanged (ADR 126 C).
_CALLBACK: ContextVar[str | None] = ContextVar("xomtra_callback", default=None)

# The stored HA access token during one refresh of a Claude token (ADR 098).
_REFRESHING: ContextVar[str | None] = ContextVar("xomtra_ha_refreshing", default=None)


class _SessionRefreshClient:
    """Upstream client of :class:`HomeAssistantProvider` that never refreshes at HA.

    The HA token of a connector sign-in is revoked right after it, so a refresh at HA
    would fail. Instead the refresh "returns" the stored HA access token again; its id
    names the session, which :meth:`HomeAssistantProvider._extract_upstream_claims`
    checks. Everything else (the code exchange at sign-in) goes to HA as usual.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def refresh_token(
        self, url: str, *, refresh_token: str | None = None, **_: Any
    ) -> dict[str, Any]:
        access = _REFRESHING.get()
        if not access:
            raise OAuthError(error="invalid_grant", description="Sign in again")
        return {"access_token": access, "token_type": "Bearer"}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


@dataclass(slots=True)
class HomeAssistantLogin:
    """Admin GUI sign-in through HA; the HA token is revoked right after the lookup."""

    ha_url: str
    ha_auth_url: str
    client_id: str
    redirect_uri: str
    http: httpx2.AsyncClient | None = None
    # ADR 126 D: the data account is no administrator, so an HA administrator's sign-in
    # lists HA's users once with the administrator's own token, before it is revoked.
    # None: the listing failed (it is audited, the sign-in goes on).
    on_directory: Callable[[HAUser, dict[str, DirectoryUser] | None], Awaitable[object]] | None = (
        None
    )
    # XOMTRA_HA_REQUIRE_MFA (ADR 115): an administrator without two-factor is refused,
    # so no listing at all for them (owner's decision N261-O1, 2026-12-07).
    directory_needs_mfa: bool = False
    # Called when the HA token of a sign-in could not be revoked (it is audited).
    # The user is None when it could not be read. The hook must not raise.
    on_unrevoked: Callable[[HAUser | None], Awaitable[object]] | None = None

    def authorize_url(self, state: str) -> str:
        query = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "state": state,
        }
        return f"{self.ha_auth_url.rstrip('/')}/auth/authorize?{urlencode(query)}"

    async def _client(self) -> httpx2.AsyncClient:
        if self.http is None:
            self.http = httpx2.AsyncClient(timeout=10)
        return self.http

    async def exchange(self, code: str) -> HAUser:
        client = await self._client()
        try:
            resp = await client.post(
                f"{self.ha_url.rstrip('/')}/auth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": self.client_id,
                },
            )
        except httpx2.HTTPError as err:
            raise LoginError("Home Assistant is not reachable") from err
        if resp.status_code != 200:
            raise LoginError("Home Assistant did not issue a token")
        tokens = resp.json()
        access, refresh = tokens.get("access_token"), tokens.get("refresh_token")
        if not isinstance(access, str):
            raise LoginError("Home Assistant returned no access token")
        user: HAUser | None = None
        users: dict[str, DirectoryUser] | None = None
        listed = False
        try:
            user = await fetch_current_user(self.ha_url, access)
            if (
                self.on_directory is not None
                and user.admin
                and (user.mfa or not self.directory_needs_mfa)
            ):
                users, listed = await list_ha_users(self.ha_url, access), True
        except HAError as err:
            raise LoginError("The Home Assistant user could not be read") from err
        finally:
            # No refresh token: nothing to revoke the access token with; audited too.
            revoked = await self.revoke(refresh) if isinstance(refresh, str) else False
            if not revoked and self.on_unrevoked is not None:
                await self.on_unrevoked(user)
        if listed and user is not None and self.on_directory is not None:
            await self.on_directory(user, users or None)
        return user

    async def revoke(self, refresh_token: str) -> bool:
        """Revoke the HA session (refresh token and its access tokens); best effort.

        HA answers 200 also for an unknown token, so True means only "HA was asked"."""
        client = await self._client()
        try:
            resp = await client.post(
                f"{self.ha_url.rstrip('/')}/auth/revoke", data={"token": refresh_token}
            )
        except httpx2.HTTPError:
            logger.warning("Could not revoke the Home Assistant token of an admin sign-in")
            return False
        if resp.status_code != 200:
            logger.warning("Could not revoke the Home Assistant token of an admin sign-in")
            return False
        return True
