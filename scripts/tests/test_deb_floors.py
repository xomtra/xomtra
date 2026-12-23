"""The security floors of the Debian images (DEB_FLOORS) fail closed: the check in the
Dockerfiles, run with the real dpkg version comparison and a stubbed package database,
refuses a version below a floor, a missing package and an empty list of floors, and
passes the floors themselves."""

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
# CI (ubuntu) has dpkg; the negative tests must not be skipped there.
needs_dpkg = pytest.mark.skipif(
    shutil.which("dpkg") is None and not Path("/etc/debian_version").exists(),
    reason="needs dpkg --compare-versions",
)


def floors(path: Path) -> dict[str, str]:
    m = re.search(r'^ARG DEB_FLOORS="([^"]*)"$', path.read_text(), re.MULTILINE)
    assert m, f"no DEB_FLOORS in {path}"
    return dict(f.split(":", 1) for f in m.group(1).split())


def check_script(path: Path) -> str:
    """The floor check of the Dockerfile's RUN, as the shell gets it."""
    text = path.read_text().replace("\\\n", " ")  # Docker joins continued lines
    m = re.search(r"(\{ \[ -n \"\$\{DEB_FLOORS\}\" \].*?; do .*? done) ", text)
    assert m, f"no floor check in {path}"
    return m.group(1) + "\n"


def run_check(tmp_path: Path, dockerfile: Path, deb_floors: str, installed: dict[str, str]) -> int:
    db = tmp_path / "db"
    db.mkdir(parents=True, exist_ok=True)
    for pkg, version in installed.items():
        (db / pkg).write_text(version)
    stub = tmp_path / "bin"
    stub.mkdir(parents=True, exist_ok=True)
    # dpkg-query -W -f='${Version}' PKG: the version from the stub database, else exit 1.
    (stub / "dpkg-query").write_text(
        f'#!/bin/sh\nfor a; do p=$a; done; cat "{db}/$p" 2>/dev/null || exit 1\n'
    )
    (stub / "dpkg-query").chmod(0o755)
    script = f"set -e\nDEB_FLOORS='{deb_floors}'\n" + check_script(dockerfile)
    env = {"PATH": f"{stub}:/usr/bin:/bin"}
    args = ["sh", "-c", script]
    return subprocess.run(args, env=env, check=False, capture_output=True).returncode  # noqa: S603


def below(version: str) -> str:
    """A Debian version just below ``version`` (``~`` sorts before everything)."""
    return version + "~"


def test_same_floors_everywhere() -> None:
    values = [floors(p) for p in DOCKERFILES]
    assert all(v == values[0] for v in values), values
    # OpenSSL CVE-2026-107494/-124709 (#257), glibc CVE-2026-136270 (#295),
    # shadow CVE-2026-150246 (login.defs, passwd).
    required = {
        "libssl3t64",
        "openssl",
        "openssl-provider-legacy",
        "libc6",
        "libc-bin",
        "login.defs",
        "passwd",
    }
    assert set(values[0]) >= required


@needs_dpkg
@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.parent.name)
def test_floor_check_on_the_real_floors(tmp_path: Path, dockerfile: Path) -> None:
    real = floors(dockerfile)
    arg = " ".join(f"{k}:{v}" for k, v in real.items())
    assert run_check(tmp_path, dockerfile, arg, real) == 0
    for pkg, version in real.items():
        assert run_check(tmp_path / pkg, dockerfile, arg, {**real, pkg: below(version)}) == 1, pkg
        missing = {k: v for k, v in real.items() if k != pkg}
        assert run_check(tmp_path / f"{pkg}-gone", dockerfile, arg, missing) == 1, pkg
    assert run_check(tmp_path / "empty", dockerfile, "", real) == 1


@needs_dpkg
@pytest.mark.parametrize(
    ("installed", "ok"),
    [
        ({"a": "1.2-1", "b": "1.2-1"}, True),
        ({"a": "1.2-2", "b": "1.3-1"}, True),
        ({"a": "1.1-9", "b": "1.2-1"}, False),
        ({"a": "1.2-1"}, False),
        ({}, False),
    ],
)
def test_floor_check_cases(tmp_path: Path, installed: dict[str, str], ok: bool) -> None:
    rc = run_check(tmp_path, DOCKERFILES[0], "a:1.2-1 b:1.2-1", installed)
    assert (rc == 0) is ok


@needs_dpkg
@pytest.mark.parametrize(
    ("version", "ok"),
    [
        ("1:4.17.5-0+deb13u1", True),
        ("1:4.17.5-0+deb13u2", True),
        ("2:4.0-1", True),
        ("1:4.17.4-2+deb13u1", False),  # the vulnerable shadow of CVE-2026-150246
        ("4.17.9-1", False),  # no epoch is epoch 0, below epoch 1
        ("0:9.9-1", False),
    ],
)
def test_floor_check_with_epoch(tmp_path: Path, version: str, ok: bool) -> None:
    """A floor with an epoch (``pkg:1:ver``) splits at the first colon only, and the
    epoch counts: the shadow floors 1:4.17.5-0+deb13u1 refuse 1:4.17.4 and epoch 0."""
    for dockerfile in DOCKERFILES:
        rc = run_check(
            tmp_path / dockerfile.parent.name,
            dockerfile,
            "passwd:1:4.17.5-0+deb13u1",
            {"passwd": version},
        )
        assert (rc == 0) is ok, (dockerfile, version)
        assert (
            run_check(
                tmp_path / f"{dockerfile.parent.name}-gone",
                dockerfile,
                "passwd:1:4.17.5-0+deb13u1",
                {},
            )
            == 1
        )
