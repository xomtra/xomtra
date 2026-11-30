"""scripts/ci/release-branch.sh: which branch a release tag must be on (release.yml)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

GIT = shutil.which("git") or "git"
SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "release-branch.sh"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - git with fixed arguments
        [GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, name: str) -> str:
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
         "commit", "--allow-empty", "-qm", name)  # fmt: skip
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> dict[str, str | Path]:
    """main: a - b(v0.12.1) - c(0.13 work); release/0.12: b - fix; origin refs as CI sees them."""
    work = tmp_path / "work"
    subprocess.run([GIT, "init", "-q", "-b", "main", str(work)], check=True)  # noqa: S603
    a = _commit(work, "a")
    b = _commit(work, "release 0.12.1")
    c = _commit(work, "0.13 work")
    _git(work, "checkout", "-q", "-b", "release/0.12", b)
    fix = _commit(work, "fix for 0.12.2")
    _git(work, "update-ref", "refs/remotes/origin/main", c)
    _git(work, "update-ref", "refs/remotes/origin/release/0.12", fix)
    _git(work, "checkout", "-q", "--orphan", "stray")
    stray = _commit(work, "stray")
    return {"work": work, "a": a, "b": b, "c": c, "fix": fix, "stray": stray}


def _run(repo: dict[str, str | Path], tag: str, sha: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - this repository's script, fixed arguments
        [str(SCRIPT), tag, sha, str(repo["work"])], check=False, capture_output=True, text=True
    )


def test_patch_of_older_line_on_its_maintenance_branch(repo: dict[str, str | Path]) -> None:
    done = _run(repo, "v0.12.2", str(repo["fix"]))
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "release/0.12"


def test_new_line_on_main(repo: dict[str, str | Path]) -> None:
    done = _run(repo, "v0.13.0", str(repo["c"]))
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "main"


def test_line_with_maintenance_branch_is_not_taken_from_main(
    repo: dict[str, str | Path],
) -> None:
    """A v0.12.x tag on a commit of main only (0.13 work) is refused."""
    done = _run(repo, "v0.12.2", str(repo["c"]))
    assert done.returncode != 0
    assert "does not point to a commit of release/0.12" in done.stderr


def test_commit_on_both_uses_the_maintenance_branch(repo: dict[str, str | Path]) -> None:
    done = _run(repo, "v0.12.1", str(repo["b"]))
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "release/0.12"


def test_fix_of_older_line_is_not_a_new_minor(repo: dict[str, str | Path]) -> None:
    """v0.13.0 on the fix of release/0.12 (not on main) is refused."""
    done = _run(repo, "v0.13.0", str(repo["fix"]))
    assert done.returncode != 0
    assert "does not point to a commit of main" in done.stderr


def test_commit_on_no_branch_is_refused(repo: dict[str, str | Path]) -> None:
    for tag in ("v0.12.2", "v0.13.0"):
        done = _run(repo, tag, str(repo["stray"]))
        assert done.returncode != 0, tag


@pytest.mark.parametrize("tag", ["0.12.2", "v0.12", "v0.12.2;x", "vX.Y.Z", "v0.12.2-rc.1 x"])
def test_not_a_release_tag(repo: dict[str, str | Path], tag: str) -> None:
    done = _run(repo, tag, str(repo["fix"]))
    assert done.returncode != 0
    assert "not a release tag" in done.stderr
