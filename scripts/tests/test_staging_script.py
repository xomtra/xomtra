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

ISSUER = "https://token.actions.githubusercontent.com"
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


def run(
    tmp_path: Path, *, sums: str | None = None, cosign_rc: int = 0, docker: str | None = None
) -> tuple[int, str]:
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
    # cosign accepts only the release identity of this tag and the GitHub issuer.
    identity = (
        f"https://github.com/xomtra/xomtra/.github/workflows/release.yml@refs/tags/v{VERSION}"
    )
    _stub(
        bin_dir,
        "cosign",
        f'[ "$1" = verify ] && [[ "$*" == *"--certificate-identity {identity} "* ]] '
        f'&& [[ "$*" == *"--certificate-oidc-issuer {ISSUER}"* ]] '
        f"|| exit 3\nexit {cosign_rc}\n",
    )
    _stub(
        bin_dir,
        "docker",
        f'echo docker "$@" >> "{tmp_path}/docker.calls"\n' + (docker or "exit 1\n"),
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "OUT": str(tmp_path / "out"),
        "SOAK_MINUTES": "0",
    }
    proc = subprocess.run(  # noqa: S603
        ["/bin/bash", str(SCRIPT), f"v{VERSION}"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = (tmp_path / "docker.calls").read_text() if (tmp_path / "docker.calls").exists() else ""
    started = "\n".join(c for c in calls.splitlines() if " up " in c or " run " in c)
    (tmp_path / "stderr").write_text(proc.stderr)
    return proc.returncode, started


def test_a_verified_release_gets_to_docker(tmp_path: Path) -> None:
    rc, started = run(tmp_path)
    assert rc != 0  # the docker stub fails
    assert "up --no-start" in started


def test_startup_does_not_wait_for_the_first_commit_of_the_stream(tmp_path: Path) -> None:
    """The stream reports healthy only after its first commit (300 s by default)."""
    docker = 'case "$*" in *" up "*|run\\ *) exit 0 ;; *) exit 1 ;; esac\n'
    run(tmp_path, docker=docker)
    calls = (tmp_path / "docker.calls").read_text().splitlines()
    waits = [c for c in calls if "--wait" in c]
    assert waits, calls
    assert all("ingest-stream" not in c for c in waits), waits
    assert any(" up -d ingest-stream" in c for c in calls), calls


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


def test_a_token_in_the_output_is_removed_and_fails_the_run(tmp_path: Path) -> None:
    """The output is a public artifact: a log that echoes the fake HA token is removed."""
    args = tmp_path / "run.args"
    docker = f"""case "$*" in
  *--no-start*) exit 0 ;;
  run\\ *) echo "$@" > "{args}"; exit 0 ;;
  logs\\ *) cat "{args}" 2>/dev/null; exit 0 ;;
  *) exit 1 ;;
esac
"""
    rc, _ = run(tmp_path, docker=docker)
    token = next(
        a.split("=", 1)[1]
        for a in args.read_text().split()
        if a.startswith("XOMTRA_FAKE_HA_TOKEN=")
    )
    assert len(token) >= 16
    out = tmp_path / "out"
    assert rc != 0
    assert not (out / "replay-ha.log").exists()
    assert all(token not in f.read_text() for f in out.iterdir() if f.is_file())
    assert "fake HA token is in" in (tmp_path / "stderr").read_text()
