"""Signs lists of reports as the maintainer would, with a key made for each run."""

import base64
import hashlib
from collections.abc import Mapping

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from spike.common.signed import Approved, fingerprint


class Signer:
    def __init__(self, key_id: bytes = b"\x07" * 8) -> None:
        self.private, self.key_id = Ed25519PrivateKey.generate(), key_id

    @property
    def public(self) -> str:
        raw = self.private.public_key().public_bytes_raw()
        return base64.b64encode(b"Ed" + self.key_id + raw).decode()

    def sign(self, content: bytes, comment: str = "xomtra-reports-v1 5") -> bytes:
        signature = self.private.sign(hashlib.blake2b(content, digest_size=64).digest())
        first = base64.b64encode(b"ED" + self.key_id + signature).decode()
        last = base64.b64encode(self.private.sign(signature + comment.encode())).decode()
        return f"untrusted comment: x\n{first}\ntrusted comment: {comment}\n{last}\n".encode()


def approve(reports: Mapping[str, str]) -> Approved:
    """``reports``: name -> SQL."""
    signer = Signer()
    content = "".join(f"{fingerprint(sql)}  {name}\n" for name, sql in reports.items()).encode()
    return Approved(content, signer.sign(content), signer.public, oldest=1)
