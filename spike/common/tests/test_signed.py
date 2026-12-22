"""Only a list that the maintainer signed for this purpose is believed."""

import base64
import hashlib

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from spike.common.signed import ApprovalError, approved_reports, fingerprint

ONE, TWO = fingerprint("SELECT 1"), fingerprint("SELECT 2")
LIST = f"{ONE}  report one\n{TWO}  report-two\n".encode()


class Signer:
    def __init__(self, key_id: bytes = b"\x07" * 8) -> None:
        self.private, self.key_id = Ed25519PrivateKey.generate(), key_id

    @property
    def public(self) -> str:
        raw = self.private.public_key().public_bytes_raw()
        return base64.b64encode(b"Ed" + self.key_id + raw).decode()

    def sign(self, content: bytes, comment: str = "xomtra-reports-v1 2026-01-05") -> bytes:
        signature = self.private.sign(hashlib.blake2b(content, digest_size=64).digest())
        first = base64.b64encode(b"ED" + self.key_id + signature).decode()
        last = base64.b64encode(self.private.sign(signature + comment.encode())).decode()
        return f"untrusted comment: x\n{first}\ntrusted comment: {comment}\n{last}\n".encode()


OWNER = Signer()


def test_a_signed_list_is_read() -> None:
    found = approved_reports(LIST, OWNER.sign(LIST), OWNER.public)
    assert found == {"report one": ONE, "report-two": TWO}


def test_a_list_changed_together_with_its_fingerprints_is_refused() -> None:
    changed = LIST.replace(ONE.encode(), fingerprint("SELECT 3").encode())
    with pytest.raises(ApprovalError, match="does not match"):
        approved_reports(changed, OWNER.sign(LIST), OWNER.public)


def test_another_key_even_with_the_same_id_is_refused() -> None:
    for other in (Signer(), Signer(b"\x08" * 8)):
        with pytest.raises(ApprovalError, match="refused"):
            approved_reports(LIST, other.sign(LIST), OWNER.public)


@pytest.mark.parametrize("signature", [b"", b"\xff", LIST])
def test_a_missing_or_broken_signature_is_refused(signature: bytes) -> None:
    with pytest.raises(ApprovalError, match="refused"):
        approved_reports(LIST, signature, OWNER.public)


def test_a_file_signed_for_another_purpose_is_refused() -> None:
    for comment in ("xomtra-news-v1 seq=1", "", "xomtra-reports-v10"):
        with pytest.raises(ApprovalError):
            approved_reports(LIST, OWNER.sign(LIST, comment), OWNER.public)


@pytest.mark.parametrize(
    "line",
    [
        "",
        f"{ONE} one space",
        f"{ONE}  ",
        f"{ONE.upper()}  upper",
        f"{ONE[1:]}  short",
        f"{TWO}  report one",
        f"{ONE}  carriage\r",
    ],
)
def test_a_signed_list_with_a_wrong_line_is_refused_whole(line: str) -> None:
    content = LIST + f"{line}\n".encode()
    with pytest.raises(ApprovalError, match="line 3"):
        approved_reports(content, OWNER.sign(content), OWNER.public)


def test_a_fingerprint_sees_every_change_but_the_line_ends() -> None:
    assert fingerprint("a\r\nb") == fingerprint("a\nb")
    assert len({fingerprint(s) for s in ("a\nb", "a b", "a\nb ", "A\nb", "a\n\nb")}) == 5
