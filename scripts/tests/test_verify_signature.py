"""scripts/ci/verify-signature.sh with a stub cosign: only a missing signature is waited for."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "verify-signature.sh"


def _run(
    tmp_path: Path, answers: list[tuple[int, str]]
) -> tuple[subprocess.CompletedProcess[str], int]:
    """Runs the script with a cosign that gives ``answers`` in turn; returns the calls."""
    calls = tmp_path / "calls"
    for i, (code, err) in enumerate(answers):
        (tmp_path / f"answer{i}").write_text(f"{code}\n{err}\n")
    cosign = tmp_path / "cosign"
    cosign.write_text(
        "#!/usr/bin/env bash\n"
        f'n=$(wc -l < "{calls}" 2>/dev/null || echo 0); echo "$*" >> "{calls}"\n'
        f'f="{tmp_path}/answer$n"; code=$(head -1 "$f"); tail -n +2 "$f" >&2; exit "$code"\n'
    )
    cosign.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "VERIFY_TRIES": "3",
        "VERIFY_SLEEP": "0",
    }
    done = subprocess.run(  # noqa: S603 - the script of this repo with fixed arguments
        [str(SCRIPT), "xomtra/xomtra", "ghcr.io/xomtra/xomtra-mcp@sha256:abc", "deadbeef"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return done, len(calls.read_text().splitlines()) if calls.exists() else 0


def test_signed_passes_at_once(tmp_path: Path) -> None:
    done, calls = _run(tmp_path, [(0, "")])
    assert done.returncode == 0
    assert calls == 1


def test_waits_while_ci_still_signs(tmp_path: Path) -> None:
    done, calls = _run(tmp_path, [(10, "Error: no signatures found"), (0, "")])
    assert done.returncode == 0
    assert calls == 2


@pytest.mark.parametrize(
    "error",
    [
        "Error: no matching signatures: certificate identity mismatch",
        "Error: no matching signatures: expected workflow sha deadbeef",
        "Error: MANIFEST_UNKNOWN",
    ],
)
def test_other_failure_fails_without_retry(tmp_path: Path, error: str) -> None:
    done, calls = _run(tmp_path, [(10, error), (0, "")])
    assert done.returncode == 1
    assert calls == 1
    assert "cosign verify failed" in done.stderr


def test_gives_up_when_no_signature_comes(tmp_path: Path) -> None:
    done, calls = _run(tmp_path, [(10, "Error: no signatures found")] * 3)
    assert done.returncode == 1
    assert calls == 3
    assert "has no signature of the main CI" in done.stderr


def test_checks_identity_and_commit(tmp_path: Path) -> None:
    _run(tmp_path, [(0, "")])
    args = (tmp_path / "calls").read_text()
    assert "ci.yml@refs/heads/main" in args
    assert "--certificate-github-workflow-sha deadbeef" in args
