"""What every connector gives back, and how it says that it could not."""

from dataclasses import dataclass, field

from spike.common.contract import Row


class SourceError(Exception):
    """The source gave no usable answer. Never holds text of the source or a secret."""


@dataclass
class Pull:
    rows: list[Row] = field(default_factory=list)
    unknown_columns: list[str] = field(default_factory=list)
