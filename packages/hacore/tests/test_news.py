"""News channel client (ADR 075): signature before parsing, file rules, schedule, store.

The vectors in ``news_vectors/`` were made with the ``minisign`` tool (0.11) and a
throwaway key; the other signatures come from :class:`Signer`, which writes the same
format, so that the tests can vary every field. Independent negative tests are written
by another session (ADR 104).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import random
import urllib.error
import urllib.request
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hacore import news
from hacore.news import feed as nf
from hacore.news import fetch, keys, minisign, schedule

VECTORS = Path(__file__).parent / "news_vectors"
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def rng(seed: int) -> random.Random:
    return random.Random(seed)  # noqa: S311 - reproducible schedule, not a secret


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
        "k1": "FBA6C10B9D1BA21C",
        "k2": "016B73492BEE2142",
    }
    # The keys pinned in 0.12.0 were replaced before any file was signed with them.
    retired = {"4F3075F354B0C5DF", "3B5D355BD8B3F471"}
    assert not retired & {k.key_id[::-1].hex().upper() for k in pinned.values()}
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


def test_duplicate_of_an_expired_item_is_dropped() -> None:
    old = item(expires="2026-12-02T11:59:59Z")
    feed = accept(doc(items=[old, item(severity="info")]))
    assert feed.items == ()
    assert (feed.dropped_items, feed.expired_items) == (1, 1)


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


# -- download ----------------------------------------------------------------------------


class FakeOpener(urllib.request.OpenerDirector):
    def __init__(self, responses: dict[str, Any]) -> None:
        super().__init__()
        self.responses = responses
        self.requests: list[urllib.request.Request] = []

    def open(self, fullurl: Any, data: Any = None, timeout: Any = None) -> Any:
        self.requests.append(fullurl)
        value = self.responses[fullurl.full_url]
        if isinstance(value, Exception):
            raise value
        response = io.BytesIO(value)
        response.status = 200  # type: ignore[attr-defined]
        return response


def test_request_carries_only_version_edition_and_mark() -> None:
    data, sig = signed(doc())
    opener = FakeOpener({fetch.FEED_URL: data, fetch.SIGNATURE_URL: sig})
    got = fetch.download("0.13.0", "addon", count=True, open_=opener)
    assert got == fetch.Downloaded(data, sig)
    feed_req, sig_req = opener.requests
    assert feed_req.full_url == "https://news.xomtra.com/v1/feed.json"
    assert dict(feed_req.header_items()) == {
        "User-agent": "xomtra/0.13.0 (addon)",
        "Accept": "application/json",
        "X-xomtra-count": "1",
    }
    assert "X-xomtra-count" not in dict(sig_req.header_items())
    fetch.download("0.13.0", "addon", count=False, open_=opener)
    assert "X-xomtra-count" not in dict(opener.requests[2].header_items())


def test_user_agent_takes_nothing_else() -> None:
    for version, edition in (("0.13.0 (x) y", "addon"), ("0.13.0", "home-1")):
        with pytest.raises(ValueError, match="not allowed"):
            fetch.user_agent(version, edition)


def test_download_errors() -> None:
    http = urllib.error.HTTPError(fetch.FEED_URL, 503, "x", Message(), None)
    with pytest.raises(fetch.FetchError) as exc:
        fetch.download("0.13.0", "addon", count=True, open_=FakeOpener({fetch.FEED_URL: http}))
    assert exc.value.responded
    down = urllib.error.URLError("dns")
    with pytest.raises(fetch.FetchError) as exc:
        fetch.download("0.13.0", "addon", count=True, open_=FakeOpener({fetch.FEED_URL: down}))
    assert not exc.value.responded
    big = FakeOpener({fetch.FEED_URL: b"x" * (nf.MAX_FEED_BYTES + 1)})
    with pytest.raises(fetch.FetchError, match="too large"):
        fetch.download("0.13.0", "addon", count=False, open_=big)


class BrokenBody(io.BytesIO):
    status = 200

    def read(self, size: int | None = -1) -> bytes:
        raise TimeoutError("read timed out")


def test_a_read_error_after_the_status_line_counts_as_answered() -> None:
    class Opener(FakeOpener):
        def open(self, fullurl: Any, data: Any = None, timeout: Any = None) -> Any:
            self.requests.append(fullurl)
            return BrokenBody()

    with pytest.raises(fetch.FetchError, match="TimeoutError") as exc:
        fetch.download("0.13.0", "addon", count=True, open_=Opener({}))
    assert exc.value.responded


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirect_is_refused_not_followed(code: int) -> None:
    handler = next(h for h in fetch.opener().handlers if isinstance(h, fetch._NoRedirect))
    req = urllib.request.Request(fetch.FEED_URL)  # noqa: S310 - fixed https URL
    headers = Message()
    headers["Location"] = "https://evil.example/feed.json"
    respond = getattr(handler, f"http_error_{code}")
    with pytest.raises(urllib.error.HTTPError, match="not followed"):
        respond(req, io.BytesIO(), code, "moved", headers)


def test_user_agent_version_is_matched_whole() -> None:
    with pytest.raises(ValueError, match="not allowed"):
        fetch.user_agent("0.13.0\n", "addon")


def test_real_opener_has_no_redirects_and_verifies_tls() -> None:
    opener = fetch.opener()
    handlers = {type(h).__name__ for h in opener.handlers}
    assert "_NoRedirect" in handlers
    assert "HTTPRedirectHandler" not in handlers
    assert "HTTPCookieProcessor" not in handlers
    https = next(h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler))
    ctx = https._context  # type: ignore[attr-defined]
    assert ctx.check_hostname
    assert ctx.verify_mode.name == "CERT_REQUIRED"


# -- schedule ----------------------------------------------------------------------------


def test_first_download_waits_1_to_24_hours() -> None:
    start = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    for seed in range(50):
        state = schedule.first_state(start, rng(seed))
        assert start + timedelta(hours=1) <= state.first_due <= start + timedelta(hours=24)
        _, at = schedule.next_attempt(state, start, rng(seed))
        assert at >= state.first_due


def test_daily_slot_is_new_every_day_and_in_the_window() -> None:
    state = schedule.State(first_due=NOW - timedelta(days=10))
    slots = set()
    for day in range(20):
        midnight = datetime(2026, 12, 1, 0, 1, tzinfo=UTC) + timedelta(days=day)
        state, at = schedule.next_attempt(state, midnight, rng(day))
        assert midnight.replace(hour=0, minute=30) <= at <= midnight.replace(hour=23, minute=30)
        slots.add(at.time())
    assert len(slots) == 20


def test_started_after_the_slot() -> None:
    state = schedule.State(first_due=NOW - timedelta(days=1))
    late = datetime(2026, 12, 2, 23, 50, tzinfo=UTC)
    _, at = schedule.next_attempt(state, late, rng(1))
    assert late + timedelta(minutes=5) <= at <= late + timedelta(minutes=60)


def test_retries_and_count_mark() -> None:
    state = schedule.State(first_due=NOW - timedelta(days=1))
    assert schedule.send_count_mark(state, NOW, enabled=True)
    assert not schedule.send_count_mark(state, NOW, enabled=False)
    # DNS failure: no answer, so the next attempt carries the mark again.
    state = schedule.after_attempt(state, NOW, ok=False, responded=False, marked=True)
    assert state.retry_at == NOW + timedelta(minutes=15)
    assert schedule.send_count_mark(state, NOW, enabled=True)
    # 503: the request was answered, counted; the retry goes without the mark.
    t2 = NOW + timedelta(minutes=15)
    state = schedule.after_attempt(state, t2, ok=False, responded=True, marked=True)
    assert state.retry_at == t2 + timedelta(hours=1)
    assert not schedule.send_count_mark(state, t2, enabled=True)
    t3 = t2 + timedelta(hours=1)
    state = schedule.after_attempt(state, t3, ok=False, responded=True, marked=False)
    assert state.retry_at == t3 + timedelta(hours=4)
    t4 = t3 + timedelta(hours=4)
    state = schedule.after_attempt(state, t4, ok=False, responded=True, marked=False)
    assert state.done_day == date(2026, 12, 2)
    _, at = schedule.next_attempt(state, t4)
    assert at == datetime(2026, 12, 3, 0, 30, tzinfo=UTC)
    # A new day: the mark again.
    assert schedule.send_count_mark(state, at, enabled=True)


# -- one attempt and the store -------------------------------------------------------------


class MemoryStore:
    def __init__(self) -> None:
        self.state: schedule.State | None = None
        self.trust = nf.Trust()
        self.results: list[str] = []
        self.items: tuple[nf.Item, ...] = ()

    def load(self, initial: schedule.State) -> tuple[schedule.State, nf.Trust]:
        self.state = self.state or initial
        return self.state, self.trust

    def save_attempt(
        self,
        state: schedule.State,
        now: datetime,
        result: str,
        feed: nf.Feed | None = None,
        **_: Any,
    ) -> None:
        self.state = state
        self.results.append(result)
        if feed:
            self.trust = nf.trust_after(self.trust, feed)
            self.items = feed.items


def test_attempt_keeps_the_last_valid_state() -> None:
    store = MemoryStore()
    initial = schedule.State(first_due=NOW - timedelta(days=1))
    data, sig = signed(doc())
    opener = FakeOpener({fetch.FEED_URL: data, fetch.SIGNATURE_URL: sig})
    run: dict[str, Any] = {
        "version": "0.13.0",
        "edition": "compose",
        "count_enabled": True,
        "keys": KEYS,
    }
    state, result = news.attempt(store, initial, NOW, open_=opener, **run)
    assert result == "ok seq=5 key=k1"
    assert state.counted_day == NOW.date()
    assert [i.id for i in store.items] == ["a-1"]
    # A forged file the next day is refused and the stored items stay.
    tomorrow = NOW + timedelta(days=1)
    bad = FakeOpener({fetch.FEED_URL: data + b" ", fetch.SIGNATURE_URL: sig})
    _, result = news.attempt(store, initial, tomorrow, open_=bad, **run)
    assert result == "refused: signature does not match"
    assert [i.id for i in store.items] == ["a-1"]
    assert "X-xomtra-count" in dict(bad.requests[0].header_items())


def test_attempt_with_the_pinned_keys_refuses_a_test_key() -> None:
    store = MemoryStore()
    data, sig = signed(doc())
    opener = FakeOpener({fetch.FEED_URL: data, fetch.SIGNATURE_URL: sig})
    _, result = news.attempt(
        store,
        schedule.State(first_due=NOW),
        NOW,
        version="0.13.0",
        edition="addon",
        count_enabled=False,
        open_=opener,
    )
    assert result == "refused: signed by a key that is not pinned"


class BrokenStore(MemoryStore):
    def __init__(self, *, load: bool) -> None:
        super().__init__()
        self.broken_load = load

    def load(self, initial: schedule.State) -> tuple[schedule.State, nf.Trust]:
        if self.broken_load:
            raise RuntimeError("db down")
        return super().load(initial)

    def save_attempt(
        self,
        state: schedule.State,
        now: datetime,
        result: str,
        feed: nf.Feed | None = None,
        **_: Any,
    ) -> None:
        raise RuntimeError("db down")


def test_store_errors_do_not_leave_the_attempt() -> None:
    data, sig = signed(doc())
    initial = schedule.State(first_due=NOW)
    run: dict[str, Any] = {
        "version": "0.13.0",
        "edition": "addon",
        "count_enabled": False,
        "keys": KEYS,
    }
    opener = FakeOpener({fetch.FEED_URL: data, fetch.SIGNATURE_URL: sig})
    # Without the stored trust nothing is downloaded.
    state, result = news.attempt(BrokenStore(load=True), initial, NOW, open_=opener, **run)
    assert (state, result, opener.requests) == (initial, "store unavailable", [])
    _, result = news.attempt(BrokenStore(load=False), initial, NOW, open_=opener, **run)
    assert result == "store failed"


def test_no_download_when_the_state_changed_since_the_callers_check() -> None:
    """The caller's daily gate read ``checked``; another process finished today's
    attempts before attempt() loaded: the claim fails, nothing is sent (#215 review)."""
    from hacore.news.store import StaleAttemptError

    done = schedule.State(first_due=NOW - timedelta(days=1), done_day=NOW.date())

    class ComparingStore(MemoryStore):
        def save_attempt(
            self, state: Any, now: Any, result: Any, feed: Any = None, **kw: Any
        ) -> None:
            if kw.get("expected") is not None and kw["expected"] != self.state:
                raise StaleAttemptError("changed")
            super().save_attempt(state, now, result, feed)

    store = ComparingStore()
    store.state = done
    opener = FakeOpener({})
    _, result = news.attempt(
        store,
        schedule.State(first_due=NOW - timedelta(days=1)),
        NOW,
        version="0.13.0",
        edition="compose",
        count_enabled=True,
        keys=KEYS,
        open_=opener,  # type: ignore[arg-type]
        checked=schedule.State(first_due=NOW - timedelta(days=1)),
    )
    assert result == "attempt taken by another process"
    assert opener.requests == []
    assert store.state == done
