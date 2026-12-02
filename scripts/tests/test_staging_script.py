"""staging.sh trusts a release only after its checksums and signatures (ADR 103 point 4):
a wrong checksum, a missing entry or a failed cosign verification stops it before any
image is started. curl, cosign and docker are stubs on PATH."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "staging.sh"
VERSION = "0.14.0"
IMAGES = (
    "XOMTRA_MCP_IMAGE=ghcr.io/xomtra/xomtra-mcp:0.14.0@sha256:" + "a" * 64 + "\n"
    "XOMTRA_INGEST_IMAGE=ghcr.io/xomtra/xomtra-ingest:0.14.0@sha256:" + "b" * 64 + "\n"
)


def _archive() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"services: {}\n"
        info = tarfile.TarInfo("xomtra/deploy/compose/compose.yaml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


def run(tmp_path: Path, *, sums: str | None = None, cosign_rc: int = 0) -> tuple[int, str]:
    release = tmp_path / "release"
    release.mkdir()
    files = {
        f"xomtra-{VERSION}-compose.tar.gz": _archive(),
        f"xomtra-{VERSION}-images.env": IMAGES.encode(),
    }
    for name, data in files.items():
        (release / name).write_bytes(data)
    if sums is None:
        sums = "".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in files.items())
    (release / "SHA256SUMS").write_text(sums)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # curl -fsSLO <url>: copy the file of that name from the fake release.
    _stub(bin_dir, "curl", f'cp "{release}/$(basename "${{!#}}")" .\n')
    _stub(bin_dir, "cosign", f"exit {cosign_rc}\n")
    _stub(bin_dir, "docker", f'echo docker "$@" >> "{tmp_path}/docker.calls"\nexit 1\n')
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "OUT": str(tmp_path / "out")}
    proc = subprocess.run(  # noqa: S603
        ["/bin/bash", str(SCRIPT), f"v{VERSION}"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = (tmp_path / "docker.calls").read_text() if (tmp_path / "docker.calls").exists() else ""
    started = "\n".join(c for c in calls.splitlines() if " up " in c or " run " in c)
    return proc.returncode, started


def test_a_verified_release_gets_to_docker(tmp_path: Path) -> None:
    rc, started = run(tmp_path)
    assert rc != 0  # the docker stub fails
    assert "up --no-start" in started


@pytest.mark.parametrize(
    "case",
    ["wrong checksum", "entry missing", "signature"],
)
def test_an_unverified_release_starts_nothing(tmp_path: Path, case: str) -> None:
    if case == "signature":
        rc, started = run(tmp_path, cosign_rc=1)
    else:
        archive = f"xomtra-{VERSION}-compose.tar.gz"
        images = f"{hashlib.sha256(IMAGES.encode()).hexdigest()}  xomtra-{VERSION}-images.env\n"
        sums = {
            "wrong checksum": f"{'0' * 64}  {archive}\n{images}",
            "entry missing": images,
        }[case]
        rc, started = run(tmp_path, sums=sums)
    assert rc != 0
    assert started == "", f"{case}: docker was started: {started}"
