"""The bucket of the lake is found or created also while SeaweedFS is still starting."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/compose/seaweedfs/create-bucket.sh"
# `weed shell`: the bucket exists when the file does; a list is empty for the first $BLIND
# calls, creating an existing bucket fails, and $BROKEN fails everything.
WEED = r"""#!/bin/sh
read -r command
[ -z "${BROKEN:-}" ] || exit 1
case "$command" in
  s3.bucket.list)
    echo x >> "$STATE/lists"
    [ "$(wc -l < "$STATE/lists")" -gt "${BLIND:-0}" ] || exit 0
    [ ! -f "$STATE/bucket" ] || echo "  xomtra  size:0" ;;
  "s3.bucket.create -name xomtra")
    echo x >> "$STATE/creates"
    [ ! -f "$STATE/bucket" ] || { echo "error: bucket xomtra already exists"; exit 1; }
    touch "$STATE/bucket" ;;
esac
"""


def run(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "weed").write_text(WEED)
    (tmp_path / "weed").chmod(0o755)
    return subprocess.run(  # noqa: S603
        ["/bin/sh", str(SCRIPT)],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "STATE": str(tmp_path),
            "S3_BUCKET": "xomtra",
            "RETRY_DELAY": "0",
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_creates_the_bucket_once(tmp_path: Path) -> None:
    assert "created" in run(tmp_path).stdout
    again = run(tmp_path)
    assert (again.returncode, again.stdout) == (0, "bucket xomtra exists\n")
    assert (tmp_path / "creates").read_text() == "x\n"


@pytest.mark.parametrize("blind", ["1", "5"])
def test_an_existing_bucket_not_listed_yet_is_no_failure(tmp_path: Path, blind: str) -> None:
    (tmp_path / "bucket").touch()
    result = run(tmp_path, BLIND=blind)
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith("bucket xomtra exists\n")


def test_gives_up_when_seaweedfs_never_answers(tmp_path: Path) -> None:
    result = run(tmp_path, BROKEN="1")
    assert result.returncode == 1
    assert "neither found nor created" in result.stderr
