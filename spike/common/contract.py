"""What a dataset of a source looks like, and the check of what the source sent.

A source is not trusted (ADR 139): a wrong type or a missing column refuses the whole
pull, a column that the contract does not know is dropped and reported by name. Errors
name the dataset, the column and the kind of fault, never a value.
"""

import contextlib
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

Row = dict[str, Any]

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
INT64 = range(-(2**63), 2**63)
TEXT_LIMIT = 10_000  # characters of one value


class ContractError(Exception):
    """The contract itself is wrong, or the data does not follow it."""


class Type(StrEnum):
    INTEGER = "integer"
    NUMBER = "number"
    TEXT = "text"
    BOOLEAN = "boolean"


class Sensitivity(StrEnum):
    """Who may see a column (ADR 137, 140).

    This module only marks it. A new column is UNCLASSIFIED: it is loaded, and the server
    must show it to nobody. SECRET_ADJACENT is not even loaded.
    """

    NONE = "none"
    PII = "pii"
    UNCLASSIFIED = "unclassified"
    SECRET_ADJACENT = "secret_adjacent"  # noqa: S105 (a class of columns, no secret)


@dataclass(frozen=True)
class Column:
    name: str
    type: Type
    sensitivity: Sensitivity = Sensitivity.UNCLASSIFIED
    required: bool = False
    # Written by people or machines of the source. Said for no text: it is.
    untrusted_text: bool | None = None
    confirmed: bool = False  # by the maintainer; until then the meaning is only inferred
    purpose: str = ""  # the module or question that needs it (ADR 140)

    def __post_init__(self) -> None:
        if not NAME.fullmatch(self.name):
            raise ContractError("a column has an invalid name")
        if not isinstance(self.type, Type) or not isinstance(self.sensitivity, Sensitivity):
            raise ContractError(f"{self.name}: an unknown type or class")
        if self.sensitivity in (Sensitivity.NONE, Sensitivity.PII) and not self.confirmed:
            raise ContractError(f"{self.name}: unclassified until its meaning is confirmed")
        if self.sensitivity is Sensitivity.PII and not self.purpose.strip():
            raise ContractError(f"{self.name}: personal data are loaded only for a purpose")
        if self.untrusted_text is None:
            object.__setattr__(self, "untrusted_text", self.type is Type.TEXT)
        if self.untrusted_text and self.type is not Type.TEXT:
            raise ContractError(f"{self.name}: only a text can be untrusted text")

    @property
    def loaded(self) -> bool:
        return self.sensitivity is not Sensitivity.SECRET_ADJACENT


@dataclass(frozen=True)
class Dataset:
    name: str
    report: str  # the name of the report in the source
    key: str | tuple[str, ...]  # unique, and the order of the pages
    columns: tuple[Column, ...]

    def __post_init__(self) -> None:
        names = [c.name for c in self.columns]
        if len(set(names)) != len(names):
            raise ContractError(f"{self.name}: a column is there twice")
        fit = {c.name for c in self.columns if c.required and c.loaded}
        if not self.keys or len(set(self.keys)) != len(self.keys) or not fit.issuperset(self.keys):
            raise ContractError(f"{self.name}: the key must be a required column that is loaded")

    @property
    def keys(self) -> tuple[str, ...]:
        """The columns of the key: more than one where a row links two things."""
        return (self.key,) if isinstance(self.key, str) else self.key

    def key_of(self, row: Row) -> tuple[Any, ...]:
        return tuple(row[name] for name in self.keys)

    def unknown(self, offered: Iterable[Any]) -> list[str]:
        """Columns to report, by name; a name that is none is not repeated."""
        known = {c.name for c in self.columns}
        extra = {n if isinstance(n, str) and NAME.fullmatch(n) else "(invalid)" for n in offered}
        return sorted(extra - known)

    def check_columns(self, offered: Iterable[Any]) -> None:
        there = {n for n in offered if isinstance(n, str)}
        missing = [c.name for c in self.columns if c.loaded and c.name not in there]
        if missing:
            raise ContractError(f"{self.name}: missing columns: {', '.join(missing)}")

    def clean(self, record: Any) -> Row:
        """The columns to load of one record, each with the type of the contract."""
        if not isinstance(record, dict):
            raise ContractError(f"{self.name}: a record is not an object")
        row = {}
        for column in self.columns:
            if not column.loaded:
                continue
            value = record.get(column.name)
            if value is None:
                if column.required:
                    raise ContractError(f"{self.name}.{column.name}: a value is missing")
                continue
            if not fits(value, column.type):
                raise ContractError(f"{self.name}.{column.name}: not {column.type} or too large")
            row[column.name] = value
        return row


def is_unicode(text: str) -> bool:
    """Half of a surrogate pair is legal in JSON and can be stored nowhere."""
    with contextlib.suppress(UnicodeEncodeError):
        return text.isascii() or bool(text.encode())
    return False


def fits(value: Any, kind: Type) -> bool:
    match kind:
        case Type.BOOLEAN:
            return isinstance(value, bool)
        case Type.TEXT:
            return isinstance(value, str) and len(value) <= TEXT_LIMIT and is_unicode(value)
        case Type.INTEGER:
            return type(value) is int and value in INT64
        case Type.NUMBER:
            return (type(value) is float and math.isfinite(value)) or (
                type(value) is int and value in INT64
            )
