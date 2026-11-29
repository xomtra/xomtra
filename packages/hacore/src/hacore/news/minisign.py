"""Verification of minisign signatures (Ed25519, prehashed with BLAKE2b-512).

Only what the news channel needs (ADR 075 §3): a detached signature of one file by one of
the pinned public keys, the format of ``minisign -S`` and ``minisign -V``. The legacy
algorithm without prehash (``Ed``) is refused, so is a key that is not pinned.

Signature file (four lines)::

    untrusted comment: <anything, not verified>
    base64("ED" || key_id[8] || signature[64])         signature of BLAKE2b-512(file)
    trusted comment: <text>
    base64(global_signature[64])                       signature of signature || text
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

MAX_SIGNATURE_BYTES = 2048
_PREHASHED = b"ED"
_KEY_ALGORITHM = b"Ed"


class SignatureError(ValueError):
    """The signature is malformed, by an unknown key or does not match."""


@dataclass(frozen=True, slots=True)
class PublicKey:
    name: str  # k1, k2 (ADR 075 §3)
    key_id: bytes
    key: Ed25519PublicKey


@dataclass(frozen=True, slots=True)
class Verified:
    key_name: str
    trusted_comment: str


def _b64(text: str, size: int) -> bytes:
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SignatureError("not base64") from exc
    if len(raw) != size:
        raise SignatureError("wrong length")
    return raw


def public_key(name: str, text: str) -> PublicKey:
    """A key from the base64 line of a ``minisign -G`` public key (comment line optional)."""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    if lines and lines[0].startswith("untrusted comment:"):
        lines = lines[1:]
    if len(lines) != 1:
        raise SignatureError("a public key is one base64 line")
    raw = _b64(lines[0].strip(), 42)
    if raw[:2] != _KEY_ALGORITHM:
        raise SignatureError("not an Ed25519 minisign key")
    return PublicKey(name, raw[2:10], Ed25519PublicKey.from_public_bytes(raw[10:]))


def verify(message: bytes, signature: bytes, keys: Mapping[bytes, PublicKey]) -> Verified:
    """Verify ``signature`` (the ``.minisig`` file) of ``message`` by one of ``keys``.

    ``keys`` maps a key id to its pinned key. Raises :class:`SignatureError` for anything
    but a valid prehashed signature by a known key with a valid trusted comment.
    """
    if len(signature) > MAX_SIGNATURE_BYTES:
        raise SignatureError("signature file too large")
    try:
        text = signature.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SignatureError("signature file is not UTF-8") from exc
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) != 4:
        raise SignatureError("a signature file has four lines")
    untrusted, sig_line, trusted, global_line = (line.removesuffix("\r") for line in lines)
    if not untrusted.startswith("untrusted comment:"):
        raise SignatureError("missing untrusted comment")
    if not trusted.startswith("trusted comment: "):
        raise SignatureError("missing trusted comment")
    comment = trusted.removeprefix("trusted comment: ")
    raw = _b64(sig_line, 74)
    if raw[:2] != _PREHASHED:
        raise SignatureError("only prehashed (ED) signatures are accepted")
    key = keys.get(raw[2:10])
    if key is None:
        raise SignatureError("signed by a key that is not pinned")
    sig = raw[10:]
    try:
        key.key.verify(sig, hashlib.blake2b(message, digest_size=64).digest())
        key.key.verify(_b64(global_line, 64), sig + comment.encode("utf-8"))
    except InvalidSignature as exc:
        raise SignatureError("signature does not match") from exc
    return Verified(key.name, comment)
