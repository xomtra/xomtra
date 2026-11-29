"""The signed news file and the rules for accepting it (ADR 075 §2, §3).

:func:`accept` is the only way from downloaded bytes to a :class:`Feed`. The order is
fixed: size limit, signature of the file and of the trusted comment by a pinned key, and
only then strict JSON (no duplicate keys, no NaN), the schema and its limits, the
sequence number per key (rollback), ``issued`` and ``expires`` (freeze) and revocation.
Nothing that fails a step is parsed further or stored.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from hacore.news.minisign import PublicKey, verify

MAX_FEED_BYTES = 128 * 1024
MAX_ITEMS = 30
MAX_TITLE = 120
MAX_BODY = 4000
MAX_LIFETIME = timedelta(days=14)
MAX_CLOCK_SKEW = timedelta(minutes=5)
LANGUAGES = frozenset({"en", "cs", "de", "pl", "nl"})
SEVERITIES = frozenset({"info", "update", "security"})
EDITIONS = frozenset({"addon", "compose", "compose-light"})
PRIMARY, BACKUP = "k1", "k2"

_FEED_FIELDS = frozenset({"type", "schema", "seq", "issued", "expires", "latest", "items"})
_ITEM_FIELDS = frozenset(
    {"id", "severity", "editions", "versions", "published", "expires", "title", "body_md"}
)
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", re.ASCII)
_ID = re.compile(r"[a-z0-9-]{1,64}", re.ASCII)
_SEMVER = r"(?:0|[1-9]\d{0,5})\.(?:0|[1-9]\d{0,5})\.(?:0|[1-9]\d{0,5})(?:-[0-9A-Za-z.]{1,32})?"
_VERSION = re.compile(_SEMVER, re.ASCII)
_RANGE = re.compile(rf"(?:>=|<=|>|<|=)?{_SEMVER}(?:,(?:>=|<=|>|<|=)?{_SEMVER}){{0,3}}", re.ASCII)
_COMMENT = re.compile(r"xomtra-news-v1 seq=([1-9]\d{0,15})(?: [ -~]{0,200})?", re.ASCII)
# All patterns are ASCII only (re.ASCII: \d is 0-9, not other decimal digits).
# Characters a title or body may not contain: controls other than newline and tab
# (Cc), format characters such as bidi marks, zero width and soft hyphen (Cf), lone
# surrogates (Cs), private use (Co), unassigned (Cn) and line or paragraph separators
# (Zl, Zp). Nothing to show, a way to hide or reorder text.
_FORBIDDEN = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_ALLOWED_CONTROLS = frozenset("\n\t")


class FeedError(ValueError):
    """The file is refused; the message names the rule, never the content."""


@dataclass(frozen=True, slots=True)
class Item:
    id: str
    severity: str
    editions: tuple[str, ...]
    versions: str
    published: datetime
    expires: datetime
    title: Mapping[str, str]
    body_md: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class Feed:
    key_name: str
    seq: int
    issued: datetime
    expires: datetime
    sha256: str
    latest: Mapping[str, str]
    items: tuple[Item, ...]
    revoked_keys: frozenset[str]
    dropped_items: int = 0  # invalid or a duplicate id
    expired_items: int = 0  # valid, but past their own expires


@dataclass(frozen=True, slots=True)
class Trust:
    """What the installation remembers between downloads: per key the highest accepted
    ``seq`` and the digest of that file, and the keys revoked for good."""

    max_seq: Mapping[str, int] = field(default_factory=dict)
    digest: Mapping[str, str] = field(default_factory=dict)
    revoked: frozenset[str] = frozenset()


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise FeedError("duplicate key in JSON")
        out[key] = value
    return out


def _no_constant(name: str) -> Any:
    raise FeedError(f"JSON constant {name} is not allowed")


def _time(value: Any) -> datetime:
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise FeedError("time is not YYYY-MM-DDTHH:MM:SSZ")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise FeedError("time is not a valid date") from exc


def _texts(value: Any, limit: int, *, single_line: bool) -> dict[str, str]:
    if not isinstance(value, dict) or "en" not in value or not set(value) <= LANGUAGES:
        raise FeedError("texts need en and only known languages")
    for text in value.values():
        if not isinstance(text, str) or not text.strip() or len(text) > limit:
            raise FeedError("text empty or too long")
        if single_line and ("\n" in text or "\t" in text):
            raise FeedError("text has control characters")
        if any(unicodedata.category(c) in _FORBIDDEN and c not in _ALLOWED_CONTROLS for c in text):
            raise FeedError("text has control characters")
    return dict(value)


def _item(raw: Any) -> Item:
    if not isinstance(raw, dict) or set(raw) != _ITEM_FIELDS:
        raise FeedError("item fields")
    editions = raw["editions"]
    if (
        not isinstance(raw["id"], str)
        or not _ID.fullmatch(raw["id"])
        or not isinstance(raw["severity"], str)
        or raw["severity"] not in SEVERITIES
        or not isinstance(editions, list)
        or not editions
        or not all(isinstance(e, str) and e in EDITIONS for e in editions)
        or not isinstance(raw["versions"], str)
        or not _RANGE.fullmatch(raw["versions"])
    ):
        raise FeedError("item values")
    published, expires = _time(raw["published"]), _time(raw["expires"])
    if expires <= published:
        raise FeedError("item expires before it is published")
    return Item(
        id=raw["id"],
        severity=raw["severity"],
        editions=tuple(dict.fromkeys(editions)),
        versions=raw["versions"],
        published=published,
        expires=expires,
        title=_texts(raw["title"], MAX_TITLE, single_line=True),
        body_md=_texts(raw["body_md"], MAX_BODY, single_line=False),
    )


def _parse(data: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(
            data.decode("utf-8", errors="strict"),
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constant,
        )
    except FeedError:  # duplicate key or NaN, from the hooks above
        raise
    # ValueError: also an integer literal over the digit limit of int().
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise FeedError("not strict UTF-8 JSON") from exc
    if not isinstance(doc, dict):
        raise FeedError("not a JSON object")
    return doc


def _header(doc: dict[str, Any], comment_seq: int, now: datetime) -> tuple[int, datetime, datetime]:
    if doc.get("type") != "xomtra-news":
        raise FeedError("not a xomtra-news file")
    if type(doc.get("schema")) is not int or doc["schema"] != 1:
        raise FeedError("unknown schema")
    extra = set(doc) - _FEED_FIELDS - {"revoked_keys"}
    if extra or not set(_FEED_FIELDS) - {"latest"} <= set(doc):
        raise FeedError("feed fields")
    seq = doc["seq"]
    if type(seq) is not int or seq != comment_seq:
        raise FeedError("seq differs from the trusted comment")
    issued, expires = _time(doc["issued"]), _time(doc["expires"])
    if issued > now + MAX_CLOCK_SKEW:
        raise FeedError("issued in the future")
    if expires <= issued or expires - issued > MAX_LIFETIME:
        raise FeedError("lifetime over 14 days")
    if expires <= now:
        raise FeedError("expired")
    return seq, issued, expires


def _revoked(doc: dict[str, Any], key_name: str) -> frozenset[str]:
    revoked = doc.get("revoked_keys", [])
    if not isinstance(revoked, list) or not all(isinstance(k, str) for k in revoked):
        raise FeedError("revoked_keys")
    if revoked and (key_name != BACKUP or set(revoked) != {PRIMARY}):
        raise FeedError("only k2 may revoke, and only k1")
    return frozenset(revoked)


def _latest(doc: dict[str, Any]) -> dict[str, str]:
    latest = doc.get("latest", {})
    if (
        not isinstance(latest, dict)
        or not set(latest) <= {"stable", "beta"}
        or not all(isinstance(v, str) and _VERSION.fullmatch(v) for v in latest.values())
    ):
        raise FeedError("latest")
    return dict(latest)


def _items(raw_items: Any, now: datetime) -> tuple[tuple[Item, ...], int, int]:
    if not isinstance(raw_items, list) or len(raw_items) > MAX_ITEMS:
        raise FeedError("items")
    items: dict[str, Item] = {}
    seen: set[str] = set()  # also expired ones: the first of an id wins, whatever comes
    dropped = expired = 0
    for raw in raw_items:  # a bad item is dropped, not the file (ADR 075 §2)
        try:
            item = _item(raw)
        except FeedError:
            dropped += 1
            continue
        if item.id in seen:
            dropped += 1
            continue
        seen.add(item.id)
        if item.expires <= now:  # not shown (the display checks again)
            expired += 1
        else:
            items[item.id] = item
    return tuple(items.values()), dropped, expired


def accept(
    data: bytes,
    signature: bytes,
    keys: Mapping[bytes, PublicKey],
    trust: Trust,
    now: datetime,
) -> Feed:
    """Verify, parse and check a downloaded file; raises FeedError or SignatureError."""
    if len(data) > MAX_FEED_BYTES:
        raise FeedError("file too large")
    signed = verify(data, signature, keys)  # before any parsing (T5)
    if signed.key_name in trust.revoked:
        raise FeedError("signed by a revoked key")
    comment = _COMMENT.fullmatch(signed.trusted_comment)
    if comment is None:
        raise FeedError("trusted comment is not xomtra-news-v1")
    doc = _parse(data)
    seq, issued, expires = _header(doc, int(comment.group(1)), now)
    digest = hashlib.sha256(data).hexdigest()
    known = trust.max_seq.get(signed.key_name, 0)
    if seq < known or (seq == known and trust.digest.get(signed.key_name) != digest):
        raise FeedError("seq not higher than the last accepted")
    revoked = _revoked(doc, signed.key_name)
    latest = _latest(doc)
    items, dropped, expired = _items(doc["items"], now)
    return Feed(
        key_name=signed.key_name,
        seq=seq,
        issued=issued,
        expires=expires,
        sha256=digest,
        latest=latest,
        items=items,
        revoked_keys=revoked,
        dropped_items=dropped,
        expired_items=expired,
    )


def trust_after(trust: Trust, feed: Feed) -> Trust:
    """The state to store once ``feed`` was accepted."""
    return Trust(
        max_seq={**trust.max_seq, feed.key_name: feed.seq},
        digest={**trust.digest, feed.key_name: feed.sha256},
        revoked=trust.revoked | feed.revoked_keys,
    )
