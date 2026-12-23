"""Only a list that the maintainer signed for this purpose is believed."""

import pytest

from spike.common.signed import ApprovalError, Approved, fingerprint
from spike.synth.tests.signing import Signer

ONE, TWO = fingerprint("SELECT 1"), fingerprint("SELECT 2")
LIST = f"{ONE}  report one\n{TWO}  report-two\n".encode()


OWNER = Signer()


def test_a_signed_list_is_read() -> None:
    found = Approved(LIST, OWNER.sign(LIST), OWNER.public, 5)
    assert "report one" in found
    assert "report" not in found
    assert found.allows("report one", "SELECT 1")
    for name, sql in (("report one", "SELECT 2"), ("other", "SELECT 1"), ("report one", None)):
        assert not found.allows(name, sql)


def test_an_older_list_is_refused() -> None:
    signature = OWNER.sign(LIST, "xomtra-reports-v1 4")
    assert Approved(LIST, signature, OWNER.public, 4)
    with pytest.raises(ApprovalError, match="an old one"):
        Approved(LIST, signature, OWNER.public, 5)


def test_a_list_changed_together_with_its_fingerprints_is_refused() -> None:
    changed = LIST.replace(ONE.encode(), fingerprint("SELECT 3").encode())
    with pytest.raises(ApprovalError, match="does not match"):
        Approved(changed, OWNER.sign(LIST), OWNER.public, 5)


def test_another_key_even_with_the_same_id_is_refused() -> None:
    for other in (Signer(), Signer(b"\x08" * 8)):
        with pytest.raises(ApprovalError, match="refused"):
            Approved(LIST, other.sign(LIST), OWNER.public, 5)


@pytest.mark.parametrize("signature", [b"", b"\xff", LIST])
def test_a_missing_or_broken_signature_is_refused(signature: bytes) -> None:
    with pytest.raises(ApprovalError, match="refused"):
        Approved(LIST, signature, OWNER.public, 5)


def test_a_file_signed_for_another_purpose_is_refused() -> None:
    for comment in (
        "xomtra-news-v1 5",
        "",
        "xomtra-reports-v10 5",
        "xomtra-reports-v1",
        "xomtra-reports-v1 x",
    ):
        with pytest.raises(ApprovalError):
            Approved(LIST, OWNER.sign(LIST, comment), OWNER.public, 5)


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
        Approved(content, OWNER.sign(content), OWNER.public, 5)


def test_a_fingerprint_sees_every_change_but_the_line_ends() -> None:
    assert fingerprint("a\r\nb") == fingerprint("a\nb")
    assert len({fingerprint(s) for s in ("a\nb", "a b", "a\nb ", "A\nb", "a\n\nb")}) == 5
