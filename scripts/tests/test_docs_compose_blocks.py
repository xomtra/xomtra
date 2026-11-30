"""The copy-paste blocks of the Docker Compose guides run as pasted (no values to fill in)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DOCS = [REPO / "docs/setup" / n for n in ("docker.md", "backup.md", "uninstall.md")]
FIND = "--format '{{.Label \"com.docker.compose.project.working_dir\"}}'"


def _blocks() -> list[tuple[str, str]]:
    found = []
    for path in DOCS:
        text = path.read_text(encoding="utf-8")
        for block in re.findall(r"```bash\n(.*?)```", text, re.DOTALL):
            if block.startswith("(\n"):
                found.append((path.name, block))
    return found


BLOCKS = _blocks()


def test_guides_have_the_blocks() -> None:
    # install, address, upgrade, backup (x3), stop, delete
    assert len(BLOCKS) == 8


@pytest.mark.parametrize(("name", "block"), BLOCKS)
def test_block_is_a_strict_subshell(name: str, block: str) -> None:
    lines = block.splitlines()
    assert lines[0] == "(", name
    assert lines[-1] == ")", name
    assert lines[1] == "set -eu", name
    for shell in ("bash", "sh"):
        path = shutil.which(shell)
        if path:
            # The block is only parsed (-n), never run; it comes from this repository.
            subprocess.run([path, "-n"], input=block, text=True, check=True)  # noqa: S603


@pytest.mark.parametrize(("name", "block"), BLOCKS)
def test_block_finds_the_installation_or_creates_it(name: str, block: str) -> None:
    if "tar -xzf" in block and '-C "$HOME"' in block:
        assert 'cd "$HOME/xomtra/deploy/compose"' in block  # the install
    else:
        assert FIND in block, name
        assert 'case "$D" in */xomtra/deploy/compose)' in block, name


def test_version_is_set_in_every_block_that_downloads() -> None:
    for name, block in BLOCKS:
        if "$VERSION" in block:
            assert re.search(r"^VERSION=", block, re.MULTILINE), name


def test_delete_asks_first() -> None:
    deletes = [b for _, b in BLOCKS if "down -v" in b]
    assert deletes
    for block in deletes:
        assert block.index("read -r answer < /dev/tty") < block.index("down -v")
        assert '[ "$answer" = DELETE ]' in block


def test_backup_block_is_the_same_everywhere() -> None:
    backups = {b for _, b in BLOCKS if "xomtra-backup/" in b}
    assert len(backups) == 1
