"""The security floors of the Debian images (DEB_FLOORS) fail closed: the check in the
Dockerfiles, run with the real dpkg version comparison and a stubbed package database,
refuses a version below the floor and a missing package, and passes the floor itself."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILES = [
    ROOT / "services/mcp-server/Dockerfile",
    ROOT / "services/ingest/Dockerfile",
    ROOT / "addon/xomtra/Dockerfile",
]
FLOOR = "3.5.10-1~deb13u1"


def floors(path: Path) -> str:
    m = re.search(r'^ARG DEB_FLOORS="([^"]*)"$', path.read_text(), re.MULTILINE)
    assert m, f"no DEB_FLOORS in {path}"
    return m.group(1)


def check_script(path: Path) -> str:
    """The floor loop of the Dockerfile's RUN, as the shell gets it."""
    text = path.read_text().replace("\\\n", " ")  # Docker joins continued lines
    m = re.search(r"for floor in \$\{DEB_FLOORS\}; do (.*?) done ", text)
    assert m, f"no floor check in {path}"
    return "for floor in ${DEB_FLOORS}; do " + m.group(1) + " done\n"


def test_same_floors_everywhere() -> None:
    values = {floors(p) for p in DOCKERFILES}
    assert len(values) == 1, values
    pkgs = {f.split(":", 1)[0] for f in values.pop().split()}
    assert pkgs >= {"libssl3t64", "openssl", "openssl-provider-legacy"}


@pytest.mark.skipif(shutil.which("dpkg") is None, reason="needs dpkg --compare-versions")
@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.parent.name)
@pytest.mark.parametrize(
    ("installed", "ok"),
    [
        ({"a": FLOOR, "b": FLOOR}, True),
        ({"a": "3.5.10-2", "b": "3.6.0-1"}, True),
        ({"a": "3.5.9-1~deb13u1", "b": FLOOR}, False),  # below the floor
        ({"a": FLOOR}, False),  # b missing: fail closed
        ({}, False),
    ],
)
def test_floor_check(tmp_path: Path, dockerfile: Path, installed: dict[str, str], ok: bool) -> None:
    db = tmp_path / "db"
    db.mkdir()
    for pkg, version in installed.items():
        (db / pkg).write_text(version)
    stub = tmp_path / "bin"
    stub.mkdir()
    # dpkg-query -W -f='${Version}' PKG: the version from the stub database, else exit 1.
    (stub / "dpkg-query").write_text(
        f'#!/bin/sh\nfor a; do p=$a; done; cat "{db}/$p" 2>/dev/null || exit 1\n'
    )
    (stub / "dpkg-query").chmod(0o755)
    script = f"set -e\nDEB_FLOORS='a:{FLOOR} b:{FLOOR}'\n" + check_script(dockerfile)
    env = {"PATH": f"{stub}:/usr/bin:/bin"}
    rc = subprocess.run(["sh", "-c", script], env=env, check=False, capture_output=True).returncode  # noqa: S603, S607
    assert (rc == 0) is ok
