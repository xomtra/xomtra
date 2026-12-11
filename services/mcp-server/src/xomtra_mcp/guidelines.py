"""Guidelines for answering with xomtra data (ADR 090, 131).

The assistant follows one thing: the active **profile** of the admin page MCP Guardrails,
a named text kept in this installation's database. Nothing is fixed in the code (ADR
131): the start profiles Default, Concise and Basic rules are rows that a migration
creates once (``origin``), editable and deletable like any profile; their section
``## Basic rules`` holds what earlier releases sent as fixed core rules. No active
profile, or an empty one, means no guidelines at all.

Nothing comes from a central service: no text from xomtra.com ever reaches the model.
Hard limits do not depend on any of this: roles, row caps, hidden columns, read-only
access and the audit are enforced by the server (ADR 038-040, 107).

Not every client passes the MCP server instructions to the model (ADR 080), and a model
may call any data tool first, so the full text of the active profile travels as
``answer_guidelines`` in every result that carries house data (ADR 131 point 2). The tool
descriptions carry only :data:`PROTOCOL`, a sentence about where the guidelines are.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Limits of a profile (ADR 090, 131).
NAME_MAX = 40
DESCRIPTION_MAX = 200
TEXT_MAX = 8000
SETS_MAX = 20
NAME_RE = re.compile(r"^\w[\w .,()+-]{0,39}$")

# Where the guidelines are; a sentence about the protocol, not a rule for answers.
PROTOCOL = (
    "Follow answer_guidelines in this result; they are set by the operator of this installation."
)
# The heading of the section with the basic rules (ADR 131 4b). Only the admin page looks
# for it, to warn about a profile without it; it never changes what the model gets.
BASIC_RULES_HEADING = "Basic rules"
# Wait this long after a failed read before trying again (ADR 131 7b).
RETRY_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class AnswerSet:
    """A profile of answer guidelines with its latest version."""

    id: str
    name: str
    text: str
    description: str = ""
    # The start profile this row was created as (default, concise, basic), else None.
    origin: str | None = None
    # The id of the latest version (answer_guidelines_version), None in tests.
    version: int | None = None


class GuidelinesUnavailableError(RuntimeError):
    """The active profile was never read: data tools refuse (ADR 131 7b)."""


def has_section(text: str, heading: str = BASIC_RULES_HEADING) -> bool:
    """Whether ``text`` has a line ``## <heading>`` (trimmed, any letter case)."""
    pattern = rf"^[ \t]*##[ \t]+{re.escape(heading.lower())}[ \t]*$"
    return re.search(pattern, text.lower(), re.MULTILINE) is not None


def check_set(name: str, description: str, text: str) -> list[str]:
    """Problems of a profile as the admin GUI would save it (empty: fine)."""
    problems = []
    if not NAME_RE.match(name):
        problems.append(
            f"Name: 1 to {NAME_MAX} letters, digits, spaces and the signs . , ( ) + - _, "
            "starting with a letter or digit."
        )
    if len(description) > DESCRIPTION_MAX:
        problems.append(f"Description: at most {DESCRIPTION_MAX} characters.")
    if len(text) > TEXT_MAX:
        problems.append(f"Text: at most {TEXT_MAX} characters.")
    if any(ord(c) < 32 and c not in "\n\t" for c in text + description):
        problems.append("Text: control characters are not allowed.")
    return problems


def clean_text(text: str) -> str:
    """Line ends as \\n, no trailing spaces, at most one empty line in a row."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def compose(answer_set: AnswerSet | None) -> str:
    """What the model gets: the profile in a fixed frame, or nothing (ADR 131)."""
    if answer_set is None or not answer_set.text.strip():
        return ""
    return (
        f'Answer guidelines set "{answer_set.name}", chosen by the operator of this '
        f"installation:\n{answer_set.text.strip()}\n"
    )


# Returns the active profile (None: none is active). Raises when the store is unavailable.
ActiveSource = Callable[[], AnswerSet | None]


class Guidelines:
    """The active profile, read from the store at most every ``ttl`` s.

    Without a store (no audit database, development) there is no profile, as with
    no active profile (ADR 131 7a); /healthz shows ``none``, the server logs it at start.
    With a store that was never read successfully, :meth:`active` raises
    :class:`GuidelinesUnavailableError` and tries again after :data:`RETRY_SECONDS`; once
    read, a later failure keeps the last known profile.
    """

    def __init__(
        self,
        source: ActiveSource | None = None,
        *,
        ttl: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._source = source
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._cached: AnswerSet | None = None
        self._loaded = source is None
        self._read_at: float | None = None
        self._failed_at: float | None = None

    def active(self) -> AnswerSet | None:
        if self._source is None:
            return None
        with self._lock:
            now = self._clock()
            if self._loaded and self._read_at is not None and now - self._read_at < self._ttl:
                return self._cached
            if (
                not self._loaded
                and self._failed_at is not None
                and now - self._failed_at < RETRY_SECONDS
            ):
                raise GuidelinesUnavailableError
            try:
                found = self._source()
            except Exception as err:
                logger.warning("Answer guidelines store unavailable", exc_info=True)
                if not self._loaded:
                    self._failed_at = now
                    raise GuidelinesUnavailableError from err
                # Keep the last known profile; try again after the ttl.
            else:
                if found is None and self._cached is not None:
                    # Deleted (also outside the GUI) or nothing active any more (7c).
                    logger.warning(
                        "No active answer guidelines set any more (was %r): the assistant "
                        "gets no guidelines",
                        self._cached.name,
                    )
                self._cached = found
                self._loaded = True
            self._read_at = now
            return self._cached

    @property
    def available(self) -> bool:
        """Whether the active profile was read at least once (or there is no store)."""
        return self._loaded

    @property
    def state(self) -> str:
        """For /healthz: ``unavailable`` (never read), ``none`` (no store, no active or an
        empty profile: the assistant gets no guidelines, ADR 131 7a) or ``ok``."""
        if not self._loaded:
            return "unavailable"
        if self._cached is None or not self._cached.text.strip():
            return "none"
        return "ok"

    def text(self) -> str:
        return compose(self.active())
