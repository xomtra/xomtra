"""Independent negative test: nothing from the news channel reaches a model (ADR 075 §6).

Written by a different session than the code (ADR 104). The MCP server, its tools and
prompts, the ingest and the worker never import ``hacore.news`` nor read schema ``news``;
only the admin GUI may (PR 2).
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
PATTERN = re.compile(
    r"hacore\.news|from hacore import[^\n]*\bnews\b|(\bnews|\"news\")\s*\.\s*(\w|\")"
)


def test_only_the_admin_imports_the_news_channel() -> None:
    offenders = []
    for root in ("services", "packages/hacore/src/hacore"):
        for path in (REPO / root).rglob("*.py"):
            rel = path.relative_to(REPO).as_posix()
            if "/tests/" in rel or rel.startswith("packages/hacore/src/hacore/news/"):
                continue
            if "/xomtra_mcp/admin/" in rel:  # the admin GUI is the one consumer (PR 2)
                continue
            if PATTERN.search(path.read_text(encoding="utf-8")):
                offenders.append(rel)
    assert offenders == []


def test_the_check_finds_an_import() -> None:
    """Control: the pattern catches the usual ways of importing the channel."""
    for line in (
        "import hacore.news",
        "from hacore.news.store import PostgresNewsStore",
        "from hacore import lake, news",
        "SELECT title FROM news.item",
        "SELECT max_seq FROM news.key_state",
        "DELETE FROM news.revoked_key",
        'SELECT * FROM "news"."feed_state"',
        "SELECT * FROM news . dismissal",
    ):
        assert PATTERN.search(line), line
