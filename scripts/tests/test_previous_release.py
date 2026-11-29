"""scripts/ci/previous-release.sh: N-1 of the upgrade tests is never the checked out commit."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

GIT = shutil.which("git") or "git"
SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "previous-release.sh"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - git and this repository's script, fixed arguments
        [GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, name: str) -> str:
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "--allow-empty",
        "-qm",
        name,
    )
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run([GIT, "init", "-q", "--bare", str(origin)], check=True)  # noqa: S603
    subprocess.run([GIT, "init", "-q", str(work)], check=True)  # noqa: S603
    _git(work, "remote", "add", "origin", str(origin))
    return origin, work


def _tag(work: Path, tag: str, annotated: bool = True) -> None:
    if annotated:
        _git(
            work, "-c", "user.name=t", "-c", "user.email=t@example.com", "tag", "-a", tag, "-m", tag
        )
    else:
        _git(work, "tag", tag)
    _git(work, "push", "-q", "origin", tag)


def _previous(work: Path) -> str:
    return subprocess.run(  # noqa: S603 - git and this repository's script, fixed arguments
        [str(SCRIPT), str(work)], check=True, capture_output=True, text=True
    ).stdout.strip()


def test_highest_stable_tag_before_this_commit(tmp_path: Path) -> None:
    _, work = _repo(tmp_path)
    _commit(work, "a")
    _tag(work, "v0.9.0", annotated=False)
    _commit(work, "b")
    _tag(work, "v0.10.0")
    _commit(work, "c")
    _tag(work, "v0.11.0-rc.1")
    _commit(work, "d")
    assert _previous(work) == "v0.10.0"


def test_release_tag_of_this_commit_is_skipped(tmp_path: Path) -> None:
    """A tag pushed while the CI of its commit runs has no release yet (0.12.0)."""
    _, work = _repo(tmp_path)
    _commit(work, "a")
    _tag(work, "v0.11.0")
    _commit(work, "release")
    _tag(work, "v0.12.0")
    assert _previous(work) == "v0.11.0"
    _tag(work, "v0.12.1", annotated=False)
    assert _previous(work) == "v0.11.0"


def test_later_commit_upgrades_from_the_new_release(tmp_path: Path) -> None:
    _, work = _repo(tmp_path)
    _commit(work, "a")
    _tag(work, "v0.11.0")
    _commit(work, "release")
    _tag(work, "v0.12.0")
    _commit(work, "next")
    assert _previous(work) == "v0.12.0"
