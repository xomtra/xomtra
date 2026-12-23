"""Independent negative tests of the signed list (#359), by another session than its code.

They sign with a key of their own and build the signature file here, so that every part of
it can be wrong alone.
"""

import base64
import hashlib
from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hacore.news.feed import FeedError, Trust, accept
from hacore.news.minisign import public_key
from spike.common.signed import LIST_LIMIT, ApprovalError, Approved, fingerprint

KEY, KEY_ID = Ed25519PrivateKey.generate(), b"\x01\x02\x03\x04\x05\x06\x07\x08"
PUBLIC = base64.b64encode(b"Ed" + KEY_ID + KEY.public_key().public_bytes_raw()).decode()
GOOD = "xomtra-reports-v1 7"
SQL = "SELECT a\nFROM b"
LINE = f"{fingerprint(SQL)}  things"
LIST = LINE.encode() + b"\n"


def parts(content: bytes, comment: str = GOOD) -> tuple[bytes, bytes]:
    """The signature of the content and the one over it and the comment."""
    first = KEY.sign(hashlib.blake2b(content, digest_size=64).digest())
    return first, KEY.sign(first + comment.encode())


def signature_file(
    first: bytes,
    last: bytes,
    comment: str = GOOD,
    *,
    untrusted: str = "x",
    head: bytes = b"ED" + KEY_ID,
) -> bytes:
    lines = [
        f"untrusted comment: {untrusted}",
        base64.b64encode(head + first).decode(),
        f"trusted comment: {comment}",
        base64.b64encode(last).decode(),
    ]
    return ("\n".join(lines) + "\n").encode()


def sign(content: bytes, comment: str = GOOD) -> bytes:
    return signature_file(*parts(content, comment), comment)


def read(content: bytes, signature: bytes | None = None, oldest: int = 7) -> Approved:
    return Approved(content, sign(content) if signature is None else signature, PUBLIC, oldest)


def test_the_list_of_these_tests_is_good() -> None:
    assert read(LIST).allows("things", SQL)
    assert read(LIST[:-1]).allows("things", SQL)  # the last line needs no end


# ---- is it signed --------------------------------------------------------------------------


@pytest.mark.parametrize("part", [0, 1])
def test_no_bit_of_a_signature_may_differ(part: int) -> None:
    for position in range(64):
        both = [bytearray(p) for p in parts(LIST)]
        both[part][position] ^= 1
        with pytest.raises(ApprovalError, match="refused"):
            read(LIST, signature_file(bytes(both[0]), bytes(both[1])))


def test_no_byte_of_the_list_may_differ() -> None:
    signature = sign(LIST)
    for position in range(len(LIST)):
        changed = bytearray(LIST)
        changed[position] ^= 1
        with pytest.raises(ApprovalError, match="does not match"):
            read(bytes(changed), signature)


@pytest.mark.parametrize("content", [b"", LIST[:-1], LIST + b"\n", LIST * 2, b"\n" + LIST])
def test_a_list_that_was_cut_or_grew_is_refused(content: bytes) -> None:
    with pytest.raises(ApprovalError, match="does not match"):
        read(content, sign(LIST))


@pytest.mark.parametrize("content", [b"\xff\xfe", b"no list", LIST + LIST])
def test_the_signature_is_checked_before_the_list_is_read(content: bytes) -> None:
    with pytest.raises(ApprovalError, match="does not match"):
        read(content, sign(LIST))


def test_the_list_is_measured_before_anything_else() -> None:
    fill = LIST + b"x" * (LIST_LIMIT - len(LIST))
    with pytest.raises(ApprovalError, match="line 2"):
        read(fill)
    with pytest.raises(ApprovalError, match="too large"):
        read(fill + b"x")


@pytest.mark.parametrize("head", [b"Ed" + KEY_ID, b"ed" + KEY_ID, b"ED" + KEY_ID[::-1]])
def test_another_algorithm_or_key_id_is_refused(head: bytes) -> None:
    with pytest.raises(ApprovalError, match="refused"):
        read(LIST, signature_file(*parts(LIST), head=head))


def test_the_old_algorithm_is_refused_even_when_it_would_fit() -> None:
    """``Ed`` signs the file itself and not its hash."""
    first = KEY.sign(LIST)
    signature = signature_file(first, KEY.sign(first + GOOD.encode()), head=b"Ed" + KEY_ID)
    with pytest.raises(ApprovalError, match="prehashed"):
        read(LIST, signature)


@pytest.mark.parametrize("lines", [0, 1, 2, 3, 5])
def test_a_signature_file_has_all_its_lines_and_no_other(lines: int) -> None:
    text = sign(LIST).decode().splitlines(keepends=True)
    with pytest.raises(ApprovalError, match="refused"):
        read(LIST, "".join([*text, "one more\n"][:lines]).encode())


@pytest.mark.parametrize("key", ["", " ", "x", PUBLIC[:-4], PUBLIC + "\n" + PUBLIC, "ž"])
def test_without_one_whole_public_key_nothing_is_approved(key: str) -> None:
    with pytest.raises(ApprovalError, match="refused"):
        Approved(LIST, sign(LIST), key, 7)


# ---- what is it signed for -----------------------------------------------------------------


@pytest.mark.parametrize(
    "comment",
    [
        "xomtra-news-v1 seq=7",
        "xomtra-reports-v1",
        "xomtra-reports-v1 ",
        "xomtra-reports-v2 7",
        "xomtra-reports-v17",
        "Xomtra-reports-v1 7",
        " xomtra-reports-v1 7",
        "x xomtra-reports-v1 7",
        "xomtra-reports-v1  7",
        "xomtra-reports-v1\t7",
        "xomtra-reports-v1\u00a07",
        "xomtra-reports-v1 7 ",
        "xomtra-reports-v1 7\r",
        "xomtra-reports-v1 7 xomtra-news-v1 seq=7",
        "xomtra-reports-v1 07",
        "xomtra-reports-v1 0",
        "xomtra-reports-v1 -7",
        "xomtra-reports-v1 +7",
        "xomtra-reports-v1 7.0",
        "xomtra-reports-v1 7_0",
        "xomtra-reports-v1 0x7",
        "xomtra-reports-v1 \uff17",
        "xomtra-reports-v1 \u0667",
        "xomtra-reports-v1 1000000000",
    ],
)
def test_only_the_exact_purpose_and_a_plain_number_are_accepted(comment: str) -> None:
    with pytest.raises(ApprovalError):
        read(LIST, sign(LIST, comment), oldest=1)


def test_the_purpose_cannot_be_written_in_afterwards() -> None:
    """A good signature by the right key for something else, made to look like a list."""
    first, last = parts(LIST, "xomtra-news-v1 seq=7")
    for signature in (
        signature_file(first, last),  # the comment replaced
        signature_file(first, parts(b"another list")[1]),  # and its signature from another list
        signature_file(first, last, "xomtra-news-v1 seq=7", untrusted=GOOD),
        signature_file(first, last, f"{GOOD} xomtra-news-v1 seq=7"),
    ):
        with pytest.raises(ApprovalError):
            read(LIST, signature)


def test_the_number_cannot_be_raised_afterwards() -> None:
    first, last = parts(LIST, "xomtra-reports-v1 6")
    with pytest.raises(ApprovalError, match="an old one"):
        read(LIST, signature_file(first, last, "xomtra-reports-v1 6"))
    with pytest.raises(ApprovalError, match="does not match"):
        read(LIST, signature_file(first, last, GOOD))


def test_numbers_are_compared_as_numbers() -> None:
    assert "things" in read(LIST, sign(LIST, "xomtra-reports-v1 10"), oldest=9)
    with pytest.raises(ApprovalError, match="an old one"):
        read(LIST, sign(LIST, "xomtra-reports-v1 9"), oldest=10)


def test_a_signed_list_of_reports_is_no_news() -> None:
    """The other way round: the format of the key is shared, a file is not."""
    pinned = public_key("k1", PUBLIC)
    with pytest.raises(FeedError, match="trusted comment"):
        accept(LIST, sign(LIST), {pinned.key_id: pinned}, Trust(), datetime.now(UTC))


# ---- what is on it -------------------------------------------------------------------------

HASH = fingerprint("other")


@pytest.mark.parametrize(
    "line",
    [
        "# a comment",
        " ",
        f"{HASH}",
        f"{HASH}  ",
        f"{HASH}\tother",
        f"{HASH}\t\tother",
        f"{HASH} *other",  # how sha256sum marks a binary file
        f"{HASH}   other",
        f" {HASH}  other",
        f"{HASH}0  other",
        f"{HASH[:-1]}g  other",
        f"{HASH[:-1]}\uff11  other",
        f"{'0' * 32}  other",
        f"\ufeff{HASH}  other",
        f"{HASH}  oth\0er",
        f"{HASH}  oth\ter",
        f"{HASH}  oth\x1b[8mer",
        f"{HASH}  oth\x0ber",
        f"{HASH}  other\r",
        f"{HASH}  {'n' * 201}",
        f"{HASH}  things",  # there already, with another fingerprint
        LINE,  # and with the same one
    ],
)
@pytest.mark.parametrize("last", [True, False])
def test_one_wrong_line_refuses_the_whole_list(line: str, last: bool) -> None:
    rest = "" if last else f"\n{fingerprint('more')}  more\n"
    with pytest.raises(ApprovalError, match=r"^line 2 of the list of reports is wrong$"):
        read(LIST + line.encode() + rest.encode())


@pytest.mark.parametrize("content", [b"\xef\xbb\xbf" + LIST, b"\n", LIST.replace(b"\n", b"\r\n")])
def test_a_list_saved_in_another_way_is_refused(content: bytes) -> None:
    with pytest.raises(ApprovalError, match="line 1"):
        read(content)


@pytest.mark.parametrize("encoding", ["utf-16", "cp1250"])
def test_a_signed_list_in_another_encoding_is_refused(encoding: str) -> None:
    with pytest.raises(ApprovalError):
        read(f"{HASH}  zálohy\n".encode(encoding))


def test_an_empty_list_approves_nothing() -> None:
    empty = read(b"")
    assert "" not in empty
    assert not empty.allows("", "")


def test_only_the_exact_name_is_on_the_list() -> None:
    found = read(LIST + f"{HASH}  {'n' * 200}\n".encode())
    assert found.allows("n" * 200, "other")
    for name in ("", "thing", "things ", " things", "Things", "\uff54hings", LINE, HASH):
        assert name not in found
        assert not found.allows(name, SQL)


def test_a_fingerprint_counts_only_for_its_own_report() -> None:
    found = read(LIST + f"{HASH}  other\n".encode())
    assert found.allows("other", "other")
    assert not found.allows("other", SQL)
    assert not found.allows("things", "other")


@pytest.mark.parametrize(
    "sql",
    [
        "",
        SQL + " ",
        SQL + "\n",
        SQL + "\0",
        SQL + "--",
        SQL.lower(),
        SQL.replace("\n", "\r"),
        SQL.replace("\n", "\r\r\n"),
        SQL.replace("\n", "\n\r"),
        SQL.replace("\n", "\u2028"),
        SQL.replace(" ", "\u00a0"),
        SQL.replace("a", "\u0430"),  # looks the same
        SQL.replace("a", "a\u200b"),
        "\ufeff" + SQL,
        SQL.encode(),
        [SQL],
        {"sqlText": SQL},
        fingerprint(SQL),
        None,
        True,
    ],
)
def test_no_other_sql_has_the_fingerprint(sql: object) -> None:
    assert not read(LIST).allows("things", sql)


def test_the_fingerprint_is_what_sha256sum_gives() -> None:
    """So that the maintainer can check a line of the list without this code."""
    assert fingerprint("SELECT 'ž'\r\n") == hashlib.sha256("SELECT 'ž'\r\n".encode()).hexdigest()


@pytest.mark.parametrize("extra", [" ", *"\x7f\x85\x9b\xa0\xad\u200b\u202e\u2028\u0455\uff53"])
@pytest.mark.parametrize("where", ["{0}other", "oth{0}er", "other{0}"])
def test_a_name_has_nothing_that_a_reader_would_not_see(extra: str, where: str) -> None:
    """Two names that look the same could have two fingerprints."""
    name = where.format(extra)
    content = LIST + f"{HASH}  {name}\n".encode()
    if name == "oth er":
        assert name in read(content)
        return
    with pytest.raises(ApprovalError, match="line 2"):
        read(content)
