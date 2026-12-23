"""Independent negative tests of #384, part 2: signed tokens and the sign-in settings.

Written by another session than the change (ADR 104). joserfc is now a direct dependency:
the admin GUI's sign-in with Entra ID decides with it who comes in, so every way of getting
an ID token past the signature or a claim is tried here. The second half pins what the new
FastMCP could have opened in the settings of both sign-ins. Synthetic data only.
"""

from __future__ import annotations

import base64
import hmac
import json
import time
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastmcp.server.auth.redirect_validation import validate_redirect_uri
from joserfc import jwe, jwt
from joserfc.jwk import ECKey, RSAKey
from pydantic import SecretStr, ValidationError

from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.admin.oidc import EntraOIDC, LoginError
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import CLAUDE_REDIRECT_URIS, Settings
from xomtra_mcp.server import build_auth
from xomtra_mcp.tokens import MemoryTokenStore

TENANT = "00000000-0000-0000-0000-000000000001"
OTHER_TENANT = "00000000-0000-0000-0000-000000000009"
CLIENT = "00000000-0000-0000-0000-000000000002"
NONCE = "nonce-of-this-sign-in"
KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})
FOREIGN = RSAKey.generate_key(2048, parameters={"kid": "k1"})
PUBLIC_PEM = KEY.public_key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)


def issuer(tenant: str = TENANT) -> str:
    return f"https://login.microsoftonline.com/{tenant}/v2.0"


def claims(**changed: Any) -> dict[str, Any]:
    now = int(time.time())
    values = {
        "iss": issuer(),
        "aud": CLIENT,
        "exp": now + 600,
        "iat": now,
        "nonce": NONCE,
        "tid": TENANT,
        "oid": "user-oid",
        **changed,
    }
    return {k: v for k, v in values.items() if v is not ...}


def signed(changed: dict[str, Any] | None = None, key: Any = KEY, **header: Any) -> str:
    head = {"alg": "RS256", "kid": "k1", **header}
    return jwt.encode(head, claims(**(changed or {})), key, algorithms=[head["alg"]])


def part(data: Any) -> str:
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Entra:
    """The tenant's signing keys and nothing else; counts how often they are read."""

    def __init__(self, *keys: Any) -> None:
        self.keys, self.reads, self.urls = list(keys or [KEY]), 0, set[str]()

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.reads += 1
        self.urls.add(str(request.url))
        return httpx2.Response(200, json={"keys": [k.as_dict(private=False) for k in self.keys]})


def sign_in(entra: Entra) -> EntraOIDC:
    return EntraOIDC(
        tenant_id=TENANT,
        client_id=CLIENT,
        client_secret="secret",
        redirect_uri="https://mcp.example.org/admin/auth/callback",
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(entra.handler)),
    )


async def test_the_tenants_token_is_accepted() -> None:
    """Control: every refusal below differs from this token in one thing."""
    assert (await sign_in(Entra()).verify(signed(), NONCE))["oid"] == "user-oid"


def _encrypted() -> str:
    head = {"alg": "RSA-OAEP", "enc": "A128GCM", "kid": "k1"}
    return jwe.encrypt_compact(head, json.dumps(claims()).encode(), KEY)


def _tampered() -> str:
    head, _, mac = signed().split(".")
    return f"{head}.{part(claims(oid='other-oid'))}.{mac}"


def _sign(head: dict[str, Any], payload: bytes) -> str:
    """RS256 by hand, for tokens joserfc would not write."""
    text = f"{part(head)}.{part(payload)}"
    private = KEY.private_key
    assert private is not None
    return f"{text}.{part(private.sign(text.encode(), PKCS1v15(), SHA256()))}"


def _raw(payload: bytes) -> str:
    return _sign({"alg": "RS256", "kid": "k1"}, payload)


def _critical() -> str:
    head = {"alg": "RS256", "kid": "k1", "crit": ["x-unknown"], "x-unknown": True}
    return _sign(head, json.dumps(claims()).encode())


def _hmac(secret: bytes) -> str:
    """By hand: joserfc itself does not sign with a public key as the secret."""
    text = f"{part({'alg': 'HS256', 'kid': 'k1'})}.{part(claims())}"
    return f"{text}.{part(hmac.digest(secret, text.encode(), 'sha256'))}"


SIGNATURES: dict[str, Callable[[], str]] = {
    "alg none": lambda: f"{part({'alg': 'none', 'kid': 'k1'})}.{part(claims())}.",
    "alg none, other case": lambda: f"{part({'alg': 'nOnE', 'kid': 'k1'})}.{part(claims())}.",
    "no alg": lambda: f"{part({'kid': 'k1'})}.{part(claims())}.",
    "no signature": lambda: signed().rsplit(".", 1)[0] + ".",
    "changed claims": _tampered,
    "a foreign key with the same id": lambda: signed(key=FOREIGN),
    "a foreign key, id unknown": lambda: signed(key=FOREIGN, kid="k2"),
    "the foreign key in the header": lambda: signed(
        key=FOREIGN, jwk=FOREIGN.as_dict(private=False)
    ),
    "a key address in the header": lambda: signed(key=FOREIGN, jku="https://evil.example/keys"),
    "HS256 with the public key": lambda: _hmac(PUBLIC_PEM),
    "HS256 with the modulus": lambda: _hmac(str(KEY.as_dict(private=False)["n"]).encode()),
    "RS384 with the right key": lambda: signed(alg="RS384"),
    "PS256 with the right key": lambda: signed(alg="PS256"),
    "an unknown critical header": _critical,
    "encrypted, not signed": _encrypted,
    "claims are a list": lambda: _raw(b"[]"),
    "claims are no JSON": lambda: _raw(b"\xff{"),
    "two parts": lambda: ".".join(signed().split(".")[:2]),
    "four parts": lambda: signed() + ".x",
    "empty": lambda: "",
    "not base64": lambda: "%%%.%%%.%%%",
    "not ASCII": lambda: "ž.ž.ž",
}


async def test_the_hand_made_signature_is_a_good_one() -> None:
    """Control of the tokens signed by hand."""
    token = _raw(json.dumps(claims()).encode())
    assert (await sign_in(Entra()).verify(token, NONCE))["oid"] == "user-oid"


@pytest.mark.parametrize("case", SIGNATURES)
async def test_an_id_token_without_the_tenants_signature_is_refused(case: str) -> None:
    entra = Entra()
    with pytest.raises(LoginError, match="not valid"):
        await sign_in(entra).verify(SIGNATURES[case](), NONCE)
    # The keys are read again once (rotation), from the tenant's own address only.
    assert entra.reads <= 2
    assert entra.urls == {f"https://login.microsoftonline.com/{TENANT}/discovery/v2.0/keys"}


async def test_a_key_of_another_type_does_not_verify() -> None:
    """The tenant also publishes an EC key: an ES256 token is no RS256 one."""
    ec = ECKey.generate_key("P-256", parameters={"kid": "k2"})
    with pytest.raises(LoginError):
        await sign_in(Entra(KEY, ec)).verify(signed(key=ec, alg="ES256", kid="k2"), NONCE)


async def test_a_withdrawn_key_ends_with_the_next_reading_of_the_keys() -> None:
    entra = Entra(FOREIGN)
    oidc = sign_in(entra)
    assert await oidc.verify(signed(key=FOREIGN), NONCE)
    entra.keys = [KEY]
    assert await oidc.verify(signed(), NONCE)  # the new key: read again
    with pytest.raises(LoginError):
        await oidc.verify(signed(key=FOREIGN), NONCE)


PAST, SOON = int(time.time()) - 3600, int(time.time()) + 36000


@pytest.mark.parametrize(
    "changed",
    [
        {"exp": PAST},
        {"exp": ...},
        {"exp": None},
        {"exp": "9999999999"},
        {"exp": True},
        {"nbf": SOON},
        {"iat": SOON},
        {"iss": ...},
        {"iss": ""},
        {"iss": issuer(OTHER_TENANT)},
        {"iss": issuer("common")},
        {"iss": issuer() + "/"},
        {"iss": f"https://sts.windows.net/{TENANT}/"},
        {"iss": [issuer()]},
        {"aud": ...},
        {"aud": ""},
        {"aud": []},
        {"aud": "00000000-0000-0000-0000-000000000003"},
        {"aud": f"api://{CLIENT}"},
        {"aud": f"{CLIENT} "},
        {"tid": ...},
        {"tid": OTHER_TENANT},
        {"tid": None},
        {"tid": [OTHER_TENANT]},
        {"nonce": ...},
        {"nonce": ""},
        {"nonce": "nonce-of-another-sign-in"},
        {"nonce": ["nonce-of-another-sign-in"]},
    ],
    ids=str,
)
async def test_an_id_token_with_a_wrong_claim_is_refused(changed: dict[str, Any]) -> None:
    with pytest.raises(LoginError):
        await sign_in(Entra()).verify(signed(changed), NONCE)


# ---- settings of both sign-ins ------------------------------------------------------------------


def auth(mode: str, **extra: Any) -> Any:
    values: dict[str, Any] = {
        "auth_mode": mode,
        "access_mode": "public",
        "base_url": "https://xomtra.example.org",
        "jwt_signing_key": SecretStr("k" * 48),
        "audit_pg_host": "db.invalid",
        "audit_pg_password": SecretStr("x"),
    }
    if mode == "ha":
        values["ha_url"] = "http://ha.invalid:8123"
    else:
        values |= {
            "entra_tenant_id": TENANT,
            "entra_client_id": CLIENT,
            "entra_client_secret": SecretStr("secret"),
        }
    return build_auth(
        Settings(**(values | extra)),
        tokens=MemoryTokenStore(),
        access=MemoryAccessStore(),
        audit=MemoryAuditSink(),
    )


@pytest.mark.parametrize("mode", ["ha", "entra"])
def test_the_new_grants_stay_off_and_no_route_is_added(mode: str) -> None:
    provider = auth(mode)
    assert provider._workload_grant is None
    assert provider._identity_assertion is None
    assert provider._cimd_manager is None
    assert provider._require_authorization_consent is True
    assert {r.path for r in provider.get_routes(mcp_path="/mcp")} == {
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource/mcp",
        "/authorize",
        "/token",
        "/register",
        "/auth/callback",
        "/consent",
    }


@pytest.mark.parametrize("name", ["common", "organizations", "consumers"])
@pytest.mark.parametrize("spelled", [str, str.upper, str.title, " {} ".format, "{}/".format])
def test_a_shared_tenant_never_turns_the_issuer_check_off(
    name: str, spelled: Callable[[str], str]
) -> None:
    """FastMCP skips the issuer for these names. Either the settings refuse the spelling or
    the issuer is still one fixed value."""
    try:
        provider = auth("entra", entra_tenant_id=spelled(name))
    except (ValidationError, ValueError):
        return
    assert spelled is not str
    assert isinstance(provider._token_validator.issuer, str)


def test_the_issuer_of_the_one_tenant_is_checked() -> None:
    provider = auth("entra")
    assert provider._token_validator.issuer == issuer()
    assert set(provider._token_validator.audience) == {CLIENT, f"api://{CLIENT}"}


def allowed(uri: str, patterns: list[str]) -> bool:
    return validate_redirect_uri(redirect_uri=uri, allowed_patterns=patterns)


@pytest.mark.parametrize("callback", CLAUDE_REDIRECT_URIS)
def test_only_claudes_exact_callbacks_pass_the_default_list(callback: str) -> None:
    patterns = auth("entra")._allowed_client_redirect_uris
    assert allowed(callback, patterns)
    host = callback.split("/")[2]
    for uri in (
        callback + "?next=https://evil.example",
        callback + "#x",
        callback + "#",
        callback + "/",
        callback + "/../x",
        callback.replace("https:", "http:"),
        callback.replace(host, f"{host}.evil.example"),
        callback.replace(host, f"evil.{host}"),
        callback.replace(host, f"{host}:8443"),
        callback.replace(host, f"{host}@evil.example"),
        callback.replace(host, f"x@{host}"),
        f"https://{host}/",
        f"https://{host}",
    ):
        assert not allowed(uri, patterns), uri


def test_a_root_entry_of_the_operator_is_no_longer_the_whole_host() -> None:
    patterns = auth("ha", allowed_client_redirect_uris=["https://app.example/"])
    assert allowed("https://app.example/", patterns._allowed_client_redirect_uris)
    for uri in ("https://app.example/any", "https://app.example/?a=1", "https://x.app.example/"):
        assert not allowed(uri, patterns._allowed_client_redirect_uris), uri
