"""The pinned news keys refuse files of the keys retired before 0.12.1 (ADR 075 §3, §4)."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hacore.news import feed as nf
from hacore.news import keys, minisign

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
# Key ids as minisign prints them. Their private keys no longer exist, so a fresh key
# signs under the same key id: the client must refuse it because the id is not pinned.
RETIRED = {"k1": "4F3075F354B0C5DF", "k2": "3B5D355BD8B3F471"}


def sign_as(key_id: bytes, data: bytes, comment: str) -> bytes:
    private = Ed25519PrivateKey.generate()
    sig = private.sign(hashlib.blake2b(data, digest_size=64).digest())
    line = base64.b64encode(b"ED" + key_id + sig).decode()
    glob = base64.b64encode(private.sign(sig + comment.encode())).decode()
    return f"untrusted comment: test\n{line}\ntrusted comment: {comment}\n{glob}\n".encode()


@pytest.mark.parametrize("name", sorted(RETIRED))
def test_file_under_a_retired_key_id_is_refused(name: str) -> None:
    data = json.dumps({"type": "xomtra-news", "schema": 1, "seq": 1}).encode()
    sig = sign_as(bytes.fromhex(RETIRED[name])[::-1], data, "xomtra-news-v1 seq=1")
    with pytest.raises(minisign.SignatureError, match="not pinned"):
        nf.accept(data, sig, keys.pinned(), nf.Trust(), NOW)
