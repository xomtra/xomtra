"""News channel client (ADR 075): the signature before parsing, the rules of the file.

The vectors in ``news_vectors/`` were made with the ``minisign`` tool (0.11) and a
throwaway key; the other signatures come from :class:`Signer`, which writes the same
format, so that the tests can vary every field. Independent negative tests are written
by another session (ADR 104).
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hacore.news import feed as nf
from hacore.news import keys, minisign

VECTORS = Path(__file__).parent / "news_vectors"
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


class Signer:
    def __init__(self, name: str, key_id: bytes) -> None:
        self.private = Ed25519PrivateKey.generate()
        self.public = minisign.PublicKey(name, key_id, self.private.public_key())

    def sign(self, data: bytes, comment: str, *, prehash: bool = True) -> bytes:
        message = hashlib.blake2b(data, digest_size=64).digest() if prehash else data
        sig = self.private.sign(message)
        alg = b"ED" if prehash else b"Ed"
        line = base64.b64encode(alg + self.public.key_id + sig).decode()
        glob = base64.b64encode(self.private.sign(sig + comment.encode())).decode()
        return (f"untrusted comment: test\n{line}\ntrusted comment: {comment}\n{glob}\n").encode()


K1 = Signer("k1", b"\x01" * 8)
K2 = Signer("k2", b"\x02" * 8)
KEYS = {K1.public.key_id: K1.public, K2.public.key_id: K2.public}


def item(**over: Any) -> dict[str, Any]:
    return {
        "id": "a-1",
        "severity": "security",
        "editions": ["addon", "compose"],
        "versions": ">=0.10.0,<0.12.1",
        "published": "2026-12-01T08:00:00Z",
        "expires": "2027-01-01T00:00:00Z",
        "title": {"en": "Update to 0.12.1", "cs": "Aktualizujte na 0.12.1"},
        "body_md": {"en": "See https://xomtra.com/security/\n\n- one\n- two"},
        **over,
    }


def doc(**over: Any) -> dict[str, Any]:
    return {
        "type": "xomtra-news",
        "schema": 1,
        "seq": 5,
        "issued": "2026-12-01T08:00:00Z",
        "expires": "2026-12-15T08:00:00Z",
        "latest": {"stable": "0.12.1"},
        "items": [item()],
        **over,
    }


def signed(
    d: dict[str, Any], signer: Signer = K1, comment: str | None = None
) -> tuple[bytes, bytes]:
    data = json.dumps(d).encode()
    return data, signer.sign(data, comment or f"xomtra-news-v1 seq={d['seq']}")


def accept(
    d: dict[str, Any], trust: nf.Trust | None = None, signer: Signer = K1, **kw: Any
) -> nf.Feed:
    data, sig = signed(d, signer, kw.pop("comment", None))
    return nf.accept(data, sig, KEYS, trust or nf.Trust(), kw.pop("now", NOW))


# -- minisign ----------------------------------------------------------------------------


def test_vector_from_the_minisign_tool() -> None:
    key = minisign.public_key("k1", (VECTORS / "test-k1.pub").read_text())
    data = (VECTORS / "feed.json").read_bytes()
    ok = minisign.verify(data, (VECTORS / "feed.json.minisig").read_bytes(), {key.key_id: key})
    assert ok == minisign.Verified("k1", "xomtra-news-v1 seq=7")
    feed = nf.accept(
        data, (VECTORS / "feed.json.minisig").read_bytes(), {key.key_id: key}, nf.Trust(), NOW
    )
    assert feed.seq == 7
    assert [i.id for i in feed.items] == ["test-item"]


def test_vector_legacy_signature_and_changed_byte_are_refused() -> None:
    key = minisign.public_key("k1", (VECTORS / "test-k1.pub").read_text())
    data = (VECTORS / "feed.json").read_bytes()
    legacy = (VECTORS / "feed.json.legacy.minisig").read_bytes()
    with pytest.raises(minisign.SignatureError, match="prehashed"):
        minisign.verify(data, legacy, {key.key_id: key})
    with pytest.raises(minisign.SignatureError, match="does not match"):
        minisign.verify(
            data.replace(b'seq": 7', b'seq": 8'),
            (VECTORS / "feed.json.minisig").read_bytes(),
            {key.key_id: key},
        )


def test_trusted_comment_is_signed() -> None:
    data, sig = signed(doc())
    forged = sig.replace(b"seq=5", b"seq=6")
    with pytest.raises(minisign.SignatureError, match="does not match"):
        minisign.verify(data, forged, KEYS)


def test_unknown_key_and_malformed_files() -> None:
    other = Signer("k1", b"\x09" * 8)
    data, sig = signed(doc(), other)
    with pytest.raises(minisign.SignatureError, match="not pinned"):
        minisign.verify(data, sig, KEYS)
    for bad in (b"", b"x" * 3000, b"\xff\n\n\n", sig.replace(b"trusted", b"trustee")):
        with pytest.raises(minisign.SignatureError):
            minisign.verify(data, bad, KEYS)


def test_pinned_keys_are_k1_and_k2() -> None:
    pinned = keys.pinned()
    # Key ids as minisign prints them (little-endian hex).
    assert {k.name: k.key_id[::-1].hex().upper() for k in pinned.values()} == {
        "k1": "4F3075F354B0C5DF",
        "k2": "3B5D355BD8B3F471",
    }
    # A file signed by a test key is refused by the pinned keys.
    data, sig = signed(doc())
    with pytest.raises(minisign.SignatureError, match="not pinned"):
        nf.accept(data, sig, pinned, nf.Trust(), NOW)
    with pytest.raises(TypeError):  # the shared set cannot be extended at runtime
        pinned[K1.public.key_id] = K1.public  # type: ignore[index]


# -- the file ----------------------------------------------------------------------------


def test_valid_file() -> None:
    feed = accept(doc())
    assert (feed.key_name, feed.seq, feed.dropped_items) == ("k1", 5, 0)
    assert feed.items[0].title["cs"] == "Aktualizujte na 0.12.1"
    assert feed.latest == {"stable": "0.12.1"}


def test_signature_is_checked_before_parsing() -> None:
    data = b'{"type": "xomtra-news", "seq": 1, "seq": 2}'
    sig = K1.sign(b"something else", "xomtra-news-v1 seq=1")
    with pytest.raises(minisign.SignatureError):
        nf.accept(data, sig, KEYS, nf.Trust(), NOW)


@pytest.mark.parametrize(
    ("raw", "rule"),
    [
        (b'{"type": "xomtra-news", "type": "x"}', "duplicate"),
        (b'{"seq": NaN}', "NaN"),
        (b"\xef\xbb\xbf{}", "JSON"),
        (b"[" * 5000 + b"]" * 5000, "JSON|object"),
        (b"[]", "object"),
    ],
)
def test_strict_json(raw: bytes, rule: str) -> None:
    with pytest.raises(nf.FeedError, match=rule):
        nf.accept(raw, K1.sign(raw, "xomtra-news-v1 seq=1"), KEYS, nf.Trust(), NOW)


@pytest.mark.parametrize(
    ("over", "rule"),
    [
        ({"type": "other"}, "not a xomtra-news"),
        ({"schema": 2}, "schema"),
        ({"schema": True}, "schema"),
        ({"extra": 1}, "fields"),
        ({"issued": "2026-12-02T12:06:00Z", "expires": "2026-12-10T00:00:00Z"}, "future"),
        ({"expires": "2026-12-16T08:00:01Z"}, "14 days"),
        ({"issued": "2026-11-17T08:00:00Z", "expires": "2026-12-01T08:00:00Z"}, "expired"),
        ({"latest": {"stable": "1.0"}}, "latest"),
        ({"items": [item()] * 31}, "items"),
    ],
)
def test_file_rules(over: dict[str, Any], rule: str) -> None:
    with pytest.raises(nf.FeedError, match=rule):
        accept(doc(**over))


def test_seq_must_match_the_trusted_comment() -> None:
    with pytest.raises(nf.FeedError, match="seq differs"):
        accept(doc(), comment="xomtra-news-v1 seq=6")
    with pytest.raises(nf.FeedError, match="trusted comment"):
        accept(doc(), comment="other-channel seq=5")


@pytest.mark.parametrize(
    "over",
    [
        {"id": "Bad_ID"},
        {"severity": "critical"},
        {"severity": ["security"]},
        {"severity": {"x": 1}},
        {"editions": [["addon"]]},
        {"id": ["a"]},
        {"editions": ["vm"]},
        {"editions": []},
        {"versions": "latest"},
        {"expires": "2026-11-01T00:00:00Z"},
        {"title": {"cs": "no english"}},
        {"title": {"en": "two\nlines"}},
        {"title": {"en": "x" * 121}},
        {"title": {"en": "bidi " + chr(0x202E) + " text"}},
        {"body_md": {"en": "y" * 4001}},
        {"body_md": {"en": "ok", "xx": "unknown language"}},
        {"link": "https://example.com"},
    ],
)
def test_bad_item_is_dropped_not_the_file(over: dict[str, Any]) -> None:
    feed = accept(doc(items=[item(id="good"), item(**over)]))
    assert [i.id for i in feed.items] == ["good"]
    assert feed.dropped_items == 1


def test_duplicate_item_id_is_dropped() -> None:
    feed = accept(doc(items=[item(), item(severity="info")]))
    assert [i.severity for i in feed.items] == ["security"]
    assert (feed.dropped_items, feed.expired_items) == (1, 0)


def test_expired_item_is_counted_apart() -> None:
    feed = accept(doc(items=[item(), item(id="old", expires="2026-12-02T11:59:59Z")]))
    assert [i.id for i in feed.items] == ["a-1"]
    assert (feed.dropped_items, feed.expired_items) == (0, 1)


def test_only_ascii_digits() -> None:
    arabic_indic_seven = chr(0x0667)
    with pytest.raises(nf.FeedError, match="trusted comment"):
        accept(doc(), comment="xomtra-news-v1 seq=5" + arabic_indic_seven)
    with pytest.raises(nf.FeedError, match="latest"):
        accept(doc(latest={"stable": "0.12." + arabic_indic_seven}))
    feed = accept(doc(items=[item(id="good"), item(versions=">=0.1" + arabic_indic_seven + ".0")]))
    assert feed.dropped_items == 1


def test_huge_integer_is_a_feed_error() -> None:
    raw = b'{"seq": ' + b"9" * 5000 + b"}"
    with pytest.raises(nf.FeedError, match="JSON"):
        nf.accept(raw, K1.sign(raw, "xomtra-news-v1 seq=1"), KEYS, nf.Trust(), NOW)


def test_rollback_and_replay() -> None:
    first = accept(doc(seq=5))
    trust = nf.trust_after(nf.Trust(), first)
    # The same file again (a day without a new signature) is fine.
    assert accept(doc(seq=5), trust).seq == 5
    with pytest.raises(nf.FeedError, match="not higher"):
        accept(doc(seq=4), trust)
    with pytest.raises(nf.FeedError, match="not higher"):
        accept(doc(seq=5, latest={}), trust)  # same seq, other content
    assert accept(doc(seq=6), trust).seq == 6
    # seq is per key: k2 starts at its own counter.
    assert accept(doc(seq=1), trust, K2).key_name == "k2"


def test_revocation() -> None:
    with pytest.raises(nf.FeedError, match="only k2"):
        accept(doc(revoked_keys=["k1"]), signer=K1)
    with pytest.raises(nf.FeedError, match="only k2"):
        accept(doc(revoked_keys=["k2"]), signer=K2)
    feed = accept(doc(revoked_keys=["k1"]), signer=K2)
    trust = nf.trust_after(nf.Trust(), feed)
    assert trust.revoked == {"k1"}
    with pytest.raises(nf.FeedError, match="revoked"):
        accept(doc(seq=99), trust, K1)
    # Revocation is for good: a later k2 file without the field keeps it.
    later = accept(doc(seq=10), trust, K2)
    assert nf.trust_after(trust, later).revoked == {"k1"}


def test_file_too_large() -> None:
    data = b" " * (nf.MAX_FEED_BYTES + 1)
    with pytest.raises(nf.FeedError, match="too large"):
        nf.accept(data, K1.sign(data, "xomtra-news-v1 seq=1"), KEYS, nf.Trust(), NOW)
