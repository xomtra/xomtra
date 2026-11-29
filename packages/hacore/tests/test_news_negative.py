"""Independent negative tests of the news channel verification (ADR 075 sections 2 and 3; ADR 104).

Written by a different session than the code, from the ADR and the public API only
(``hacore.news.minisign.verify``/``public_key`` and ``hacore.news.feed.accept``/
``trust_after``). Files are signed here by a small signer written from the minisign
format, with throwaway keys generated per test run: the real k1/k2 do not exist yet.
The signer is checked against the vector made with ``minisign`` 0.11 in ``news_vectors``.

Every test is a forbidden case: it must end in ``FeedError`` or ``SignatureError``
(or, for a bad item, in the item being dropped), never in another exception and never
in an accepted file.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from hacore.news.feed import MAX_FEED_BYTES, FeedError, Trust, accept, trust_after
from hacore.news.minisign import PublicKey, SignatureError, public_key, verify

REFUSED = (FeedError, SignatureError)
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
VECTORS = Path(__file__).parent / "news_vectors"


# --- a minisign signer written from the format, independent of the verifier ----------


@dataclass
class SecretKey:
    name: str
    key_id: bytes
    sk: Ed25519PrivateKey

    @classmethod
    def generate(cls, name: str, key_id: bytes | None = None) -> SecretKey:
        return cls(name, key_id or os.urandom(8), Ed25519PrivateKey.generate())

    def public_line(self) -> str:
        raw = self.sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        return base64.b64encode(b"Ed" + self.key_id + raw).decode()

    def pinned(self) -> PublicKey:
        return public_key(self.name, self.public_line())


def sign(
    sk: SecretKey,
    message: bytes,
    comment: str,
    *,
    legacy: bool = False,
    alg: bytes | None = None,
    key_id: bytes | None = None,
) -> bytes:
    """A ``.minisig`` file: prehashed (``ED``) unless ``legacy`` (``Ed``, raw message)."""
    signed = message if legacy else hashlib.blake2b(message, digest_size=64).digest()
    sig = sk.sk.sign(signed)
    algorithm = alg if alg is not None else (b"Ed" if legacy else b"ED")
    line = base64.b64encode(algorithm + (key_id or sk.key_id) + sig).decode()
    global_sig = base64.b64encode(sk.sk.sign(sig + comment.encode())).decode()
    return (
        "untrusted comment: signature from minisign secret key\n"
        f"{line}\ntrusted comment: {comment}\n{global_sig}\n"
    ).encode()


def keyset(*keys: SecretKey) -> dict[bytes, PublicKey]:
    return {k.key_id: k.pinned() for k in keys}


K1 = SecretKey.generate("k1")
K2 = SecretKey.generate("k2")
KEYS = keyset(K1, K2)


def item(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "2026-12-test",
        "severity": "info",
        "editions": ["addon", "compose"],
        "versions": ">=0.10.0,<0.13.0",
        "published": "2026-12-01T08:00:00Z",
        "expires": "2027-01-01T00:00:00Z",
        "title": {"en": "Test", "cs": "Test"},
        "body_md": {"en": "Read **this**."},
    }
    base.update(over)
    return base


def feed(seq: int = 7, **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "type": "xomtra-news",
        "schema": 1,
        "seq": seq,
        "issued": "2026-12-01T08:00:00Z",
        "expires": "2026-12-15T08:00:00Z",
        "latest": {"stable": "0.13.0"},
        "items": [item()],
    }
    base.update(over)
    return base


def raw(doc: Mapping[str, Any]) -> bytes:
    return json.dumps(doc).encode()


def signed(
    doc: Mapping[str, Any] | bytes,
    key: SecretKey = K1,
    comment: str | None = None,
) -> tuple[bytes, bytes]:
    data = doc if isinstance(doc, bytes) else raw(doc)
    if comment is None:
        seq = doc["seq"] if not isinstance(doc, bytes) else 7
        comment = f"xomtra-news-v1 seq={seq}"
    return data, sign(key, data, comment)


def refused(
    data: bytes,
    sig: bytes,
    trust: Trust | None = None,
    keys: Mapping[bytes, PublicKey] = KEYS,
    now: datetime = NOW,
) -> Exception:
    with pytest.raises(REFUSED) as info:
        accept(data, sig, keys, trust or Trust(), now)
    return info.value


def item_ids(doc: Mapping[str, Any]) -> list[str]:
    data, sig = signed(doc)
    return [i.id for i in accept(data, sig, KEYS, Trust(), NOW).items]


# --- controls: without them every negative test would pass vacuously -----------------


def test_control_signer_matches_minisign_vector() -> None:
    pub = public_key("k1", (VECTORS / "test-k1.pub").read_text().splitlines()[1])
    out = verify(
        (VECTORS / "feed.json").read_bytes(),
        (VECTORS / "feed.json.minisig").read_bytes(),
        {pub.key_id: pub},
    )
    assert out.trusted_comment == "xomtra-news-v1 seq=7"


def test_control_well_formed_file_is_accepted() -> None:
    data, sig = signed(feed())
    out = accept(data, sig, KEYS, Trust(), NOW)
    assert (out.key_name, out.seq, [i.id for i in out.items]) == ("k1", 7, ["2026-12-test"])


# --- forged signature and trusted comment --------------------------------------------


@pytest.mark.parametrize("offset", [0, 1, 40, -2, -1])
def test_any_changed_byte_of_the_file_is_refused(offset: int) -> None:
    data, sig = signed(feed())
    forged = bytearray(data)
    forged[offset] ^= 0x01
    refused(bytes(forged), sig)


def test_appended_whitespace_is_refused() -> None:
    data, sig = signed(feed())
    refused(data + b" ", sig)
    refused(data + b"\n", sig)


def test_trusted_comment_changed_without_global_signature_is_refused() -> None:
    data, sig = signed(feed(seq=7))
    forged = sig.replace(b"seq=7", b"seq=8")
    refused(data, forged)


def test_trusted_comment_from_another_signature_is_refused() -> None:
    """File signature of one file combined with the comment block of another."""
    data, sig = signed(feed(seq=7))
    _, other = signed(feed(seq=99))
    lines, other_lines = sig.split(b"\n"), other.split(b"\n")
    refused(data, b"\n".join(lines[:2] + other_lines[2:]))


def test_file_signature_from_another_file_is_refused() -> None:
    data, sig = signed(feed(seq=7))
    _, other = signed(feed(seq=7, latest={"stable": "9.9.9"}))
    lines, other_lines = sig.split(b"\n"), other.split(b"\n")
    refused(data, b"\n".join(lines[:1] + other_lines[1:2] + lines[2:]))


@pytest.mark.parametrize(
    "comment",
    [
        "xomtra-news-v1 seq=70",  # prefix match of the number
        "xomtra-news-v1 seq=6",
        "xomtra-news-v1 seq=+7",
        "xomtra-news-v1 seq=7.0",
        "xomtra-news-v1 seq=\U00000667",  # Arabic-Indic digit seven, int() accepts it
        "xomtra-news-v1 seq= 7",
        "xomtra-news-v2 seq=7",
        "xomtra-other-v1 seq=7",  # same key, another channel (domain separation)
        "seq=7",
        "",
        "XOMTRA-NEWS-V1 seq=7",
    ],
)
def test_trusted_comment_not_bound_to_the_file_is_refused(comment: str) -> None:
    data, sig = signed(feed(seq=7), comment=comment)
    refused(data, sig)


def test_garbage_with_bad_signature_is_refused_before_parsing() -> None:
    """Invalid JSON with an invalid signature: the signature rule must fire, not JSON."""
    data = b'{"type": "xomtra-news", "seq": NaN, '
    with pytest.raises(SignatureError):
        accept(
            data, sign(SecretKey.generate("x"), data, "xomtra-news-v1 seq=7"), KEYS, Trust(), NOW
        )


# --- foreign and malformed keys, legacy format ----------------------------------------


def test_foreign_key_is_refused() -> None:
    data, sig = signed(feed(), key=SecretKey.generate("k1"))
    refused(data, sig)


def test_foreign_key_with_a_pinned_key_id_is_refused() -> None:
    impostor = SecretKey.generate("k1", key_id=K1.key_id)
    data, sig = signed(feed(), key=impostor)
    refused(data, sig)


def test_no_pinned_key_refuses_everything() -> None:
    data, sig = signed(feed())
    refused(data, sig, keys={})


def test_legacy_signature_without_prehash_is_refused_even_if_valid() -> None:
    data = raw(feed())
    refused(data, sign(K1, data, "xomtra-news-v1 seq=7", legacy=True))


def test_legacy_vector_from_minisign_is_refused() -> None:
    pub = public_key("k1", (VECTORS / "test-k1.pub").read_text().splitlines()[1])
    with pytest.raises(SignatureError):
        verify(
            (VECTORS / "feed.json").read_bytes(),
            (VECTORS / "feed.json.legacy.minisig").read_bytes(),
            {pub.key_id: pub},
        )


@pytest.mark.parametrize("alg", [b"Ed", b"ed", b"EE", b"\x00\x00", b"ED\x00"])
def test_prehashed_signature_under_another_algorithm_tag_is_refused(alg: bytes) -> None:
    data = raw(feed())
    refused(data, sign(K1, data, "xomtra-news-v1 seq=7", alg=alg))


@pytest.mark.parametrize(
    "line",
    [
        "",
        "not base64!",
        base64.b64encode(b"Ed" + b"\x00" * 8).decode(),  # too short
        base64.b64encode(b"Ed" + b"\x00" * 8 + b"\x00" * 33).decode(),  # too long
        base64.b64encode(b"ED" + os.urandom(40)).decode(),  # signature algorithm tag
    ],
)
def test_malformed_public_key_is_refused(line: str) -> None:
    with pytest.raises(SignatureError):
        public_key("k1", line)


@pytest.mark.parametrize(
    "mangle",
    [
        lambda s: b"",
        lambda s: s.split(b"\n", 1)[1],  # no untrusted comment line
        lambda s: b"\n".join(s.split(b"\n")[:3]),  # no global signature
        lambda s: s.replace(b"trusted comment: ", b"trusted comment:"),
        lambda s: s.replace(b"trusted comment: ", b"Trusted comment: "),
        lambda s: s + b"untrusted comment: x\n" + s,  # two signatures concatenated
        lambda s: s[:-10] + b"!!!!!!!!!\n",
        lambda s: s * 200,  # over the signature size limit
        lambda s: s.replace(b"xomtra-news-v1", "xomtra-news-v1\U000000e9".encode("latin-1")),
    ],
)
def test_malformed_signature_file_is_refused(mangle: Any) -> None:
    data, sig = signed(feed())
    refused(data, mangle(sig))


def test_random_mutations_of_the_signature_only_ever_refuse() -> None:
    """No mutation may raise anything but the two refusal errors (no crash, no accept)."""
    data, sig = signed(feed())
    rnd = random.Random(75)  # noqa: S311 - reproducible fuzzing, not crypto
    for _ in range(500):
        forged = bytearray(sig)
        for _ in range(rnd.randint(1, 4)):
            forged[rnd.randrange(len(forged))] = rnd.randrange(256)
        if bytes(forged) == sig:
            continue
        try:
            accept(data, bytes(forged), KEYS, Trust(), NOW)
        except REFUSED:
            continue
        # A byte of the untrusted comment is not covered by any signature.
        assert forged.split(b"\n")[1:] == sig.split(b"\n")[1:], bytes(forged)


# --- size ------------------------------------------------------------------------------


def test_file_one_byte_over_the_limit_is_refused_even_if_signed() -> None:
    data = raw(feed())

    def padded(size: int) -> bytes:
        return data[:-1] + b" " * (size - len(data)) + b"}"

    accept(*signed(padded(MAX_FEED_BYTES)), KEYS, Trust(), NOW)  # control: at the limit
    refused(*signed(padded(MAX_FEED_BYTES + 1)))


def test_huge_file_is_refused_by_the_size_rule_before_the_signature() -> None:
    huge = b"{" + b" " * (64 * 1024 * 1024) + b"}"
    with pytest.raises(FeedError):
        accept(huge, b"", KEYS, Trust(), NOW)


# --- strict JSON ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        json.dumps(feed(seq=7)).replace(
            '"latest": {"stable": "0.13.0"}', '"latest": {"stable": NaN}'
        ),
        json.dumps(feed(seq=7)).replace('"schema": 1', '"schema": Infinity'),
        json.dumps(feed(seq=7)).replace('"schema": 1', '"schema": -Infinity'),
        json.dumps(feed(seq=7)).replace('"schema": 1', '"schema": 1e400'),
        "[" + json.dumps(feed()) + "]",
        "",
        "null",
        "[" * 5000 + "]" * 5000,
        '{"a":' * 5000 + "1" + "}" * 5000,
    ],
)
def test_non_strict_or_hostile_json_is_refused(text: str) -> None:
    refused(*signed(text.encode()))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # same value twice, so only the duplicate rule can refuse the file
        ('"schema": 1', '"schema": 1, "schema": 1'),
        ('"seq": 7', '"seq": 7, "seq": 7'),
        ('"id": "2026-12-test"', '"id": "2026-12-test", "id": "2026-12-test"'),
        ('"stable": "0.13.0"', '"stable": "0.13.0", "stable": "0.13.0"'),
    ],
)
def test_duplicate_key_with_the_same_value_is_refused(old: str, new: str) -> None:
    text = json.dumps(feed())
    assert text.count(old) == 1
    accept(*signed(text.encode()), KEYS, Trust(), NOW)  # control: valid without it
    refused(*signed(text.replace(old, new).encode()))


def test_duplicate_key_in_item_title_is_not_shown() -> None:
    text = json.dumps(feed()).replace(
        '"title": {"en": "Test"', '"title": {"en": "Harmless", "en": "Phishing"'
    )
    data, sig = signed(text.encode())
    try:
        out = accept(data, sig, KEYS, Trust(), NOW)
    except REFUSED:
        return
    assert all("Phishing" not in i.title.values() for i in out.items)


@pytest.mark.parametrize(
    "data",
    [
        b"\xef\xbb\xbf" + raw(feed()),
        raw(feed()).decode().encode("utf-16"),
        raw(feed()).decode().encode("utf-32"),
        raw(feed()).replace(b'"Test"', b'"T\xffst"', 1),
        raw(feed()).replace(b'"Test"', b'"T\xc0\xafst"', 1),  # overlong UTF-8
    ],
)
def test_wrong_encoding_is_refused(data: bytes) -> None:
    refused(*signed(data))


def test_lone_surrogate_escape_is_not_shown() -> None:
    text = json.dumps(feed()).replace('"en": "Test"', '"en": "T\\ud800st"')
    data, sig = signed(text.encode())
    try:
        out = accept(data, sig, KEYS, Trust(), NOW)
    except REFUSED:
        return
    assert len(out.items) == 0


@pytest.mark.parametrize(
    "over",
    [
        {"type": "xomtra-other"},
        {"type": None},
        {"schema": 2},
        {"schema": "1"},
        {"schema": True},
        {"schema": 1.0},
        {"unknown": 1},
        {"latest": ["0.13.0"]},
        {"latest": {"stable": "0.13"}},
        {"latest": {"stable": "v0.13.0"}},
        {"latest": {"stable": "0.13.0\n"}},
        {"latest": {"stable": "0.13.0\U0000202e"}},
        {"latest": {"stable": " 0.13.0"}},
        {"latest": {"stable": "0.13.0 is out, see https://evil.example"}},
        {"latest": {"nightly": "0.13.0"}},
        {"items": {"0": item()}},
        {"items": None},
        {"items": "[]"},
    ],
)
def test_schema_violation_of_the_file_is_refused(over: dict[str, Any]) -> None:
    refused(*signed(feed(**over)))


# `latest` is not in the list: without it the admin only shows no version hint.
@pytest.mark.parametrize("key", ["type", "schema", "seq", "issued", "expires", "items"])
def test_missing_required_field_of_the_file_is_refused(key: str) -> None:
    doc = feed()
    del doc[key]
    refused(*signed(doc, comment="xomtra-news-v1 seq=7"))


@pytest.mark.parametrize(
    "key",
    ["id", "severity", "editions", "versions", "published", "expires", "title", "body_md"],
)
def test_item_without_a_required_field_is_dropped(key: str) -> None:
    bad = item(id="bad-item")
    del bad[key]
    data, sig = signed(feed(items=[bad, item(id="good-item")]))
    out = accept(data, sig, KEYS, Trust(), NOW)
    assert [i.id for i in out.items] == ["good-item"]
    assert out.dropped_items == 1


def test_more_than_30_items_are_never_returned() -> None:
    data, sig = signed(feed(items=[item(id=f"item-{n}") for n in range(31)]))
    try:
        out = accept(data, sig, KEYS, Trust(), NOW)
    except REFUSED:
        return
    assert len(out.items) <= 30


@pytest.mark.parametrize(
    ("seq", "comment_seq"),
    [
        (True, "1"),
        (7.0, "7"),
        ("7", "7"),
        (-1, "-1"),
        (0, "0"),
        (2**64, str(2**64)),
        (None, "None"),
    ],
)
def test_seq_must_be_a_plain_positive_integer(seq: Any, comment_seq: str) -> None:
    doc = feed()
    doc["seq"] = seq
    refused(*signed(doc, comment=f"xomtra-news-v1 seq={comment_seq}"))


# --- rollback and replay (seq per key) -------------------------------------------------


def accepted(doc: Mapping[str, Any], trust: Trust, key: SecretKey = K1) -> Trust:
    data, sig = signed(doc, key=key)
    return trust_after(trust, accept(data, sig, KEYS, trust, NOW))


def test_older_seq_of_the_same_key_is_refused() -> None:
    trust = accepted(feed(seq=10), Trust())
    refused(*signed(feed(seq=9)), trust=trust)
    refused(*signed(feed(seq=1)), trust=trust)


def test_old_file_replayed_after_a_newer_one_is_refused() -> None:
    old = signed(feed(seq=5))
    trust = accepted(feed(seq=5), Trust())
    trust = accepted(feed(seq=6), trust)
    refused(*old, trust=trust)


def test_same_seq_with_other_content_is_refused() -> None:
    trust = accepted(feed(seq=10), Trust())
    refused(*signed(feed(seq=10, latest={"stable": "9.9.9"})), trust=trust)


def test_same_seq_with_reformatted_json_is_refused() -> None:
    """Same meaning, other bytes: the digest is over bytes, so it is another file."""
    trust = accepted(feed(seq=10), Trust())
    refused(*signed(json.dumps(feed(seq=10), indent=1).encode()), trust=trust)


@pytest.mark.parametrize("backup_seq", [2, 50])
def test_backup_key_seq_does_not_reset_the_primary_counter(backup_seq: int) -> None:
    trust = accepted(feed(seq=10), Trust())
    trust = accepted(feed(seq=backup_seq), trust, key=K2)
    refused(*signed(feed(seq=9)), trust=trust)


# --- freeze and expiry -------------------------------------------------------------------


@pytest.mark.parametrize(
    "over",
    [
        {"expires": "2026-12-01T08:59:59Z"},  # already past at NOW
        {"expires": "2026-12-15T08:00:01Z"},  # 14 days + 1 s after issued
        {"issued": "2026-12-01T09:05:01Z", "expires": "2026-12-10T00:00:00Z"},  # > 5 min ahead
        # expires < issued, both within the clock skew and not past
        {"issued": "2026-12-01T09:04:00Z", "expires": "2026-12-01T09:02:00Z"},
        {"issued": "2026-12-01T08:00:00", "expires": "2026-12-15T08:00:00"},  # no zone
        {"expires": "2026-12-15T08:00:01+00:00"},  # same rule written with an offset
        {"issued": "yesterday"},
        {"issued": 1764576000},
        {"expires": None},
        {"expires": "9999-12-31T23:59:59Z"},
    ],
)
def test_frozen_expired_or_badly_dated_file_is_refused(over: dict[str, Any]) -> None:
    refused(*signed(feed(**over)))


def test_valid_file_becomes_refused_once_expired() -> None:
    data, sig = signed(feed())
    accept(data, sig, KEYS, Trust(), NOW)
    refused(data, sig, now=datetime(2026, 12, 15, 8, 0, 1, tzinfo=UTC))


def test_expired_item_is_not_shown() -> None:
    assert item_ids(feed(items=[item(expires="2026-12-01T08:59:00Z")])) == []


# --- revocation ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "revoked"),
    [
        (K1, ["k1"]),  # only k2 may revoke
        (K1, ["k2"]),  # k1 must not revoke k2
        (K2, ["k2"]),  # the backup key must not revoke itself
        (K2, ["k3"]),
        (K2, ["K1"]),
        (K2, "k1"),  # a string is not a list (iterating it gives "k" and "1")
        (K2, [["k1"]]),
        (K2, {"k1": True}),
    ],
)
def test_revocation_not_allowed_is_refused(key: SecretKey, revoked: Any) -> None:
    refused(*signed(feed(revoked_keys=revoked), key=key))


def test_revoked_primary_key_is_refused_for_good() -> None:
    trust = accepted(feed(seq=3, revoked_keys=["k1"]), Trust(), key=K2)
    assert "k1" in trust.revoked
    refused(*signed(feed(seq=100)), trust=trust)
    # A later k2 file without the list does not bring k1 back.
    trust = accepted(feed(seq=4), trust, key=K2)
    assert "k1" in trust.revoked
    refused(*signed(feed(seq=101)), trust=trust)


def test_revocation_cannot_be_undone_by_an_empty_list() -> None:
    trust = accepted(feed(seq=3, revoked_keys=["k1"]), Trust(), key=K2)
    trust = accepted(feed(seq=4, revoked_keys=[]), trust, key=K2)
    refused(*signed(feed(seq=200)), trust=trust)


# --- texts: invisible characters, control characters, ids --------------------------------

INVISIBLE = [
    "\U0000202e",  # right-to-left override
    "\U0000202d",
    "\U00002066",  # left-to-right isolate
    "\U00002068",
    "\U00002069",
    "\U0000200e",  # left-to-right mark
    "\U0000200f",
    "\U0000061c",  # Arabic letter mark
    "\U0000200b",  # zero width space
    "\U00002060",  # word joiner
    "\U0000feff",  # BOM inside text
    "\U000000ad",  # soft hyphen
    "\U00002028",  # line separator
    "\U00002029",
    "\U00000085",  # next line
    "\x00",
    "\x1b[31m",
    "\x7f",
    "\U000e0041\U000e0042",  # tag characters (hidden ASCII)
    "\U0000fff9",  # interlinear annotation anchor
    "\U0000d7fc",  # unassigned
    "\U000f0000",  # private use
]


@pytest.mark.parametrize("ch", INVISIBLE)
def test_invisible_or_control_character_in_title_is_not_shown(ch: str) -> None:
    assert item_ids(feed(items=[item(title={"en": f"Up{ch}date"})])) == []


@pytest.mark.parametrize("ch", INVISIBLE)
def test_invisible_or_control_character_in_body_is_not_shown(ch: str) -> None:
    assert item_ids(feed(items=[item(body_md={"en": f"Read{ch} **this**."})])) == []


@pytest.mark.parametrize("ch", ["\n", "\r", "\t"])
def test_line_break_in_title_is_not_shown(ch: str) -> None:
    assert item_ids(feed(items=[item(title={"en": f"Up{ch}date"})])) == []


@pytest.mark.parametrize(
    "over",
    [
        {"id": "abc\n"},  # `$` in a regex matches before a trailing newline
        {"id": "ABC"},
        {"id": "a" * 65},
        {"id": ""},
        {"id": "a_b"},
        {"id": "\U00000663"},
        {"id": 7},
        {"severity": "critical"},
        {"severity": "Security"},
        {"editions": ["addon", "vm"]},
        {"editions": "addon"},
        {"editions": []},
        {"versions": ">=0.10.0,<0.13.0\n"},
        {"versions": "*"},
        {"versions": "<script>"},
        {"title": {"cs": "Jen \U0000010desky"}},  # en is required
        {"title": {"en": "Test", "EN": "Test"}},
        {"title": {"en": "Test", "en\U0000200b": "Test"}},
        {"title": {"en": "Test", "xx": "Test"}},
        {"title": {"en": "x" * 121}},
        {"title": {"en": 1}},
        {"body_md": {"en": "x" * 4001}},
        {"body_md": {"en": ["x"]}},
        {"published": "tomorrow"},
        {"extra": "field"},  # unknown field = drop the item
    ],
)
def test_bad_item_is_dropped(over: dict[str, Any]) -> None:
    good = item(id="good-item")
    bad = item(id="bad-item", **over) if "id" not in over else item(**over)
    data, sig = signed(feed(items=[bad, good]))
    out = accept(data, sig, KEYS, Trust(), NOW)
    assert [i.id for i in out.items] == ["good-item"]
    assert out.dropped_items == 1
