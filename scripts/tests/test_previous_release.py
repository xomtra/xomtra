"""scripts/ci/previous-release.sh: N-1 of the upgrade tests is never the checked out commit."""

from __future__ import annotations

import os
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


def _publish(tmp_path: Path, *tags: str) -> None:
    """A published release: its SHA256SUMS under RELEASE_BASE."""
    for tag in tags:
        (tmp_path / "releases" / tag).mkdir(parents=True)
        (tmp_path / "releases" / tag / "SHA256SUMS").write_text("")


def _run(work: Path, tmp_path: Path, base: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "RELEASE_BASE": base or (tmp_path / "releases").as_uri()}
    return subprocess.run(  # noqa: S603 - this repository's script, fixed arguments
        [str(SCRIPT), str(work)], check=False, capture_output=True, text=True, env=env
    )


def _previous(work: Path, tmp_path: Path) -> str:
    done = _run(work, tmp_path)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_highest_stable_tag_before_this_commit(tmp_path: Path) -> None:
    _, work = _repo(tmp_path)
    _commit(work, "a")
    _tag(work, "v0.9.0", annotated=False)
    _commit(work, "b")
    _tag(work, "v0.10.0")
    _commit(work, "c")
    _tag(work, "v0.11.0-rc.1")
    _commit(work, "d")
    _publish(tmp_path, "v0.9.0", "v0.10.0", "v0.11.0-rc.1")
    assert _previous(work, tmp_path) == "v0.10.0"


def test_release_tag_of_this_commit_is_skipped(tmp_path: Path) -> None:
    """A tag pushed while the CI of its commit runs has no release yet (0.12.0)."""
    _, work = _repo(tmp_path)
    _commit(work, "a")
    _tag(work, "v0.11.0")
    _commit(work, "release")
    _tag(work, "v0.12.0")
    _publish(tmp_path, "v0.11.0", "v0.12.0")
    assert _previous(work, tmp_path) == "v0.11.0"
    _tag(work, "v0.12.1", annotated=False)
    assert _previous(work, tmp_path) == "v0.11.0"


def test_tag_without_published_release_is_skipped(tmp_path: Path) -> None:
    """Another commit while the release of a new tag is not published yet."""
    _, work = _repo(tmp_path)
    _commit(work, "a")
    _tag(work, "v0.11.0")
    _commit(work, "release")
    _tag(work, "v0.12.0")
    _commit(work, "next")
    _publish(tmp_path, "v0.11.0")
    done = _run(work, tmp_path)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "v0.11.0"
    assert "v0.12.0 has no published release" in done.stderr


def test_later_commit_upgrades_from_the_new_release(tmp_path: Path) -> None:
    _, work = _repo(tmp_path)
    _commit(work, "a")
    _tag(work, "v0.11.0")
    _commit(work, "release")
    _tag(work, "v0.12.0")
    _commit(work, "next")
    _publish(tmp_path, "v0.11.0", "v0.12.0")
    assert _previous(work, tmp_path) == "v0.12.0"


def test_no_published_stable_release_fails(tmp_path: Path) -> None:
    _, work = _repo(tmp_path)
    _commit(work, "a")
    _tag(work, "v0.1.0-rc.1")
    _commit(work, "b")
    _tag(work, "v0.1.0")
    _commit(work, "c")
    _publish(tmp_path, "v0.1.0-rc.1")
    done = _run(work, tmp_path)
    assert done.returncode != 0
    assert done.stdout == ""
    assert "no published stable release" in done.stderr


def test_unreachable_release_base_fails(tmp_path: Path) -> None:
    """A network error is not "not published": N-1 must not drop to an older release."""
    _, work = _repo(tmp_path)
    _commit(work, "a")
    _tag(work, "v0.11.0")
    _commit(work, "b")
    done = _run(work, tmp_path, base="http://127.0.0.1:9/releases")
    assert done.returncode == 2, done.stderr
    assert done.stdout == ""
    assert "cannot check the release of v0.11.0" in done.stderr
