"""Recorded results of a fixed input, kept as JSON next to the test that compares them.

Such a test says that a change of the code keeps what users and stored data see. It does
not say that the recorded result is right. When a change of the result is intended, record
it again and review the difference of the file in the same pull request:

    XOMTRA_WRITE_GOLDEN=1 uv run pytest <the test file>
"""

from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
from typing import Any

WRITE = "XOMTRA_WRITE_GOLDEN"
WIDTH = 240
SHOWN = 60  # lines of the difference


def _lines(value: Any, indent: str) -> str:
    """What fits on a line stays on one, so that a review sees which row changed."""
    short = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if not value or not isinstance(value, dict | list) or len(short) <= WIDTH:
        return short
    inner = indent + " "
    if isinstance(value, dict):
        parts = [
            f"{json.dumps(k, ensure_ascii=False)}: {_lines(v, inner)}"
            for k, v in sorted(value.items())
        ]
    else:
        parts = [_lines(v, inner) for v in value]
    opened, closed = "{}" if isinstance(value, dict) else "[]"
    return f"{opened}\n{inner}" + f",\n{inner}".join(parts) + f"\n{indent}{closed}"


def dumps(value: Any) -> str:
    return _lines(value, "") + "\n"


def check(path: Path, value: Any) -> None:
    text = dumps(value)
    if os.environ.get(WRITE) == "1":
        if os.environ.get("CI"):
            raise AssertionError(f"{WRITE} is not for CI: it would accept every result")
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return
    stored = path.read_text(encoding="utf-8")
    if stored != text:
        lines = list(
            difflib.unified_diff(
                stored.splitlines(), text.splitlines(), path.name, "this run", lineterm="", n=2
            )
        )
        more = f"\n... {len(lines) - SHOWN} more lines" if len(lines) > SHOWN else ""
        raise AssertionError("\n".join(lines[:SHOWN]) + more)
