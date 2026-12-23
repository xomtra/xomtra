"""M18: a hint which columns hold personal data or something close to a secret.

It only ever raises the class of a column (ADR 137): what looks harmless stays
``unclassified`` until a person confirms it, and no result here is ``none``. A hint gives the
rule that fired, never a value. That no rule fires proves nothing.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import pairwise

from spike.common.contract import Sensitivity

# From harmless to dangerous. UNCLASSIFIED is seen by nobody, but it can still be confirmed as
# harmless; a class above it says what a person has to look at.
ORDER = [
    Sensitivity.NONE,
    Sensitivity.UNCLASSIFIED,
    Sensitivity.PII,
    Sensitivity.SECRET_ADJACENT,
]

SECRET_WORDS = {
    "apikey", "auth", "authcode", "bearer", "certificate", "cookie", "credential", "credentials",
    "hash", "key", "otp", "passphrase", "passwd", "password", "pin", "private", "pwd", "salt",
    "secret", "sessionid", "token",
}  # fmt: skip
PERSON_WORDS = {
    "author", "birth", "contact", "creator", "email", "employee", "firstname", "initiated",
    "lastname", "login", "mail", "mobile", "operator", "owner", "person", "phone", "surname",
    "user", "username",
}  # fmt: skip
# A key of a table is no secret: "key" alone counts only next to one of these.
KEY_NEEDS = {"access", "api", "encryption", "master", "private", "ssh"}

# A source chooses its texts: every repeat that can start anywhere has an upper bound, or a
# long text would take minutes.
SECRET_VALUES = {
    "private key": re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----"),
    "token (JWT)": re.compile(r"\beyJ[\w-]{8,500}\.[\w-]{8,8000}\.[\w-]{8}"),
    "password in an address": re.compile(
        r"\b[a-z][a-z0-9+.-]{0,30}://[^\s/:@]{1,200}:[^\s/@]{1,200}@", re.I
    ),
    "password in a text": re.compile(
        r"\b(password|passwd|pwd|secret|token)\s{0,20}[=:]\s{0,20}\S", re.I
    ),
}
PERSON_VALUES = {
    "e-mail address": re.compile(r"[\w.+-]@[\w-]{1,63}\.[\w-]"),
    "domain account": re.compile(r"[A-Za-z][\w-]{1,14}\\[\w.-]"),
}


@dataclass(frozen=True)
class Hint:
    sensitivity: Sensitivity
    rules: tuple[str, ...] = ()


def words(name: str) -> list[str]:
    """``ownerEmail``, ``OWNER_EMAIL`` and ``owner-email`` are the same words."""
    parted = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name)
    return re.findall(r"[a-z]+", parted.lower())


def named(parts: list[str], wanted: set[str]) -> list[str]:
    found = set(parts) | {a + b for a, b in pairwise(parts)}
    found |= {part.removesuffix("s") for part in found}
    if "key" in found and not found & KEY_NEEDS:
        found.discard("key")
    return sorted(found & wanted)


def hint(name: str, sample: Iterable[object] = ()) -> Hint:
    """From the name of a column and some of its values. One value is enough."""
    parts = words(name)
    secret = [f"name: {word}" for word in named(parts, SECRET_WORDS)]
    person = [f"name: {word}" for word in named(parts, PERSON_WORDS)]
    decoded = (v.decode("latin-1") if isinstance(v, bytes) else v for v in sample)
    texts = [text for text in decoded if isinstance(text, str)]
    secret += [f"value: {k}" for k, p in SECRET_VALUES.items() if any(map(p.search, texts))]
    person += [f"value: {k}" for k, p in PERSON_VALUES.items() if any(map(p.search, texts))]
    if secret:
        return Hint(Sensitivity.SECRET_ADJACENT, tuple(secret))
    if person:
        return Hint(Sensitivity.PII, tuple(person))
    return Hint(Sensitivity.UNCLASSIFIED)


def raised(current: Sensitivity, found: Hint) -> Sensitivity:
    """The class of a column after a hint: never lower, and a confirmed ``none`` only gives
    way to a rule that fired."""
    if not found.rules:
        return current
    return max(current, found.sensitivity, key=ORDER.index)
