"""Public keys of the news channel, pinned in the code and so in the signed image.

``k1`` signs every file; ``k2`` is kept offline for rotation and for revoking ``k1``
(ADR 075 §3, §4). The private keys are held by the maintainer offline; CI has neither.
A new key needs a release of xomtra: that is the point of pinning.
"""

from __future__ import annotations

from functools import cache

from hacore.news.minisign import PublicKey, public_key

# Base64 lines of `minisign -G` public keys (k1, k2). Until they are set, every file is
# refused as "signed by a key that is not pinned" and the channel shows nothing.
PINNED_KEYS: dict[str, str] = {}


@cache
def pinned() -> dict[bytes, PublicKey]:
    keys = [public_key(name, text) for name, text in PINNED_KEYS.items()]
    return {key.key_id: key for key in keys}
