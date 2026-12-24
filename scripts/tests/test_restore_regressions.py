"""Regression tests of the backup and restore blocks: a guard that cannot ask, volumes
without a label, an incomplete backup, a second attempt, private files, a stop by signal.

The machine and its `docker` come from test_restore_negative.py.
"""

from __future__ import annotations

import shutil
import signal
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_restore_negative import (
    COLD,
    HOT,
    KINDS,
    RESTORE_HOT,
    Machine,
    create_bucket,
)


def newer(m: Machine) -> None:
    for v in ("secrets", "postgres-data", "seaweedfs-data", "caddy-data"):
        (m.vols / f"xomtra_{v}").mkdir()
        (m.vols / f"xomtra_{v}/newer").write_text("newer")


@pytest.mark.parametrize(("make", "restore"), KINDS)
def test_guard_when_docker_cannot_answer(tmp_path: Path, make: str, restore: str) -> None:
    m = Machine(tmp_path).install()
    date = m.backup(make)
    m.wipe()
    newer(m)
    before = m.content()
    result = m.run(restore, date, fail_at=1)
    assert result.returncode != 0
    assert m.content() == before


@pytest.mark.parametrize(("make", "restore"), KINDS)
def test_guard_sees_volumes_without_the_compose_label(
    tmp_path: Path, make: str, restore: str
) -> None:
    """migrate-from-hammond.sh creates such volumes and `docker compose down -v` leaves them."""
    m = Machine(tmp_path).install()
    date = m.backup(make)
    m.wipe()
    newer(m)
    stub = m.bin / "docker"
    stub.write_text(
        stub.read_text().replace(
            'if args[:2] == ["volume", "ls"]:',
            'if args[:2] == ["volume", "ls"] and "label=" in words:\n    done()\n'
            'if args[:2] == ["volume", "ls"]:',
        )
    )
    before = m.content()
    result = m.run(restore, date)
    assert result.returncode != 0
    assert m.content() == before


@pytest.mark.parametrize("lost", ["audit.dump", "lake", "secrets.tgz"])
def test_incomplete_backup_is_refused_before_anything_changes(tmp_path: Path, lost: str) -> None:
    m = Machine(tmp_path).install()
    date = m.backup(HOT)
    path = m.backups / date / lost
    shutil.rmtree(path) if path.is_dir() else path.unlink()
    m.wipe()
    result = m.run(RESTORE_HOT, date)
    assert result.returncode != 0
    assert (m.stack / ".env").read_text() == "PRESENT=1\n"
    assert m.content() == {}


@pytest.mark.parametrize(("make", "restore"), KINDS)
def test_present_env_survives_a_second_attempt(tmp_path: Path, make: str, restore: str) -> None:
    m = Machine(tmp_path).install()
    date = m.backup(make)
    m.wipe()
    assert m.run(restore, date, fail_at=5).returncode != 0
    for v in m.vols.iterdir():
        shutil.rmtree(v)
    assert m.run(restore, date).returncode == 0
    kept = [p.read_text() for p in m.stack.glob(".env.before-restore*")]
    assert "PRESENT=1\n" in kept


@pytest.mark.parametrize(("make", "restore"), KINDS)
def test_restored_env_is_private(tmp_path: Path, make: str, restore: str) -> None:
    """Also from a backup that was on a disk without Unix permissions."""
    m = Machine(tmp_path).install()
    date = m.backup(make)
    (m.backups / date / ".env").chmod(0o644)
    m.wipe()
    (m.stack / ".env").chmod(0o644)
    assert m.run(restore, date).returncode == 0
    files = list(m.stack.glob(".env*"))
    assert len(files) == 2
    assert not [p for p in files if p.stat().st_mode & 0o077]


@pytest.mark.parametrize("make", [COLD])
def test_no_stop_without_a_directory(tmp_path: Path, make: str) -> None:
    m = Machine(tmp_path).install()
    m.backups.write_text("a file")
    assert m.run(make).returncode != 0
    assert "compose stop" not in m.calls()


def test_bucket_with_a_longer_name_is_another(tmp_path: Path) -> None:
    result, _ = create_bucket(tmp_path, S3_BUCKET="lake", LIST="lake-old")
    assert result.stdout == "bucket lake created\n"


@pytest.mark.parametrize("shell", ["bash", "dash"])
@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_cold_backup_stopped_by_a_signal_starts_xomtra_again(
    tmp_path: Path, shell: str, sent: signal.Signals
) -> None:
    """dash does not run `trap … EXIT` when a signal ends it."""
    if not shutil.which(shell):
        pytest.skip(f"no {shell}")
    m = Machine(tmp_path, shell=shell).install()
    stub = m.bin / "docker"
    stub.write_text(
        stub.read_text().replace(
            'if args[0] == "run":\n',
            f'if args[0] == "run":\n    os.kill(os.getppid(), {int(sent)})\n',
            1,
        )
    )
    # A test run in the background ignores SIGINT and the block would inherit that.
    before = signal.signal(sent, signal.default_int_handler)
    try:
        result = m.run(COLD)
    finally:
        signal.signal(sent, before)
    assert result.returncode != 0
    assert "Backup in" not in result.stdout
    # Docker may still be stopping a service: without the stop, `up -d` takes it for running.
    assert m.calls()[-2:] == ["compose stop", "compose up -d"]


def test_the_list_of_a_hot_backup_covers_every_file(tmp_path: Path) -> None:
    m = Machine(tmp_path).install()
    made = m.backups / m.backup(HOT)
    listed = {line.split(" ", 1)[1] for line in (made / "CONTENTS").read_text().splitlines()}
    present = {f"./{p.relative_to(made)}" for p in made.rglob("*") if p.is_file()}
    assert listed == present - {"./CONTENTS"}
