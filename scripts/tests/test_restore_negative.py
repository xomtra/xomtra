"""Negative tests of the backup and restore blocks of docs/setup/backup.md.

Written by another session than the blocks. They run as pasted, against a stand-in for
`docker` that keeps the volumes as directories and packs them with the real tar: what a
block leaves behind when a step fails, when an archive is damaged and in a home directory
with an unusual name is what the test sees. CI restores with the real images
(`scripts/ci/restore-compose.sh`), but there everything works.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GUIDE = REPO / "docs/setup/backup.md"
CREATE_BUCKET = REPO / "deploy/compose/seaweedfs/create-bucket.sh"
HOT = "## Hot backup (xomtra keeps running)"
COLD = "## Cold backup (simplest)"
RESTORE_HOT = "### Restore a hot backup"
RESTORE_COLD = "### Restore a cold backup"
VOLUMES = ("secrets", "postgres-data", "seaweedfs-data", "caddy-data")
S3_SECRET = "planted-s3-secret"
SHELLS = [s for s in ("bash", "dash") if shutil.which(s)]
ODD_HOME = "it's a home & co $HOME `id` č;x"

DOCKER = r"""
import json, os, shutil, subprocess, sys
from pathlib import Path

args, state = sys.argv[1:], Path(os.environ["STATE"])
vols, log = state / "vols", state / "log"
number = len(log.read_text().splitlines()) + 1 if log.exists() else 1
backups = Path(os.environ["HOME"], "xomtra-backup")
modes = [oct(p.stat().st_mode & 0o777) for p in (backups, *backups.glob("*")) if p.exists()]
with log.open("a") as f:
    f.write(json.dumps({"args": args, "modes": modes}) + "\n")
broken = number == int(os.environ.get("FAIL_AT", "0"))
words = " ".join(args)


def done(output=""):
    # A step that fails has often written a part of its output already.
    sys.stdout.write(output[: len(output) // 2] if broken else output)
    sys.stdout.flush()
    sys.exit(1 if broken else 0)


if args[:2] == ["ps", "-a"]:
    done((state / "stack").read_text())
if args[:2] == ["volume", "ls"]:
    done("" if broken else "".join(f"{p.name}\n" for p in vols.glob("*")))
if args[0] == "inspect":
    if args[-1] != "0123456789ab":
        sys.exit("Error: No such object")
    done("sha256:stack-postgres-image\n")
if args[0] == "run":
    os.umask(0o022)  # a container does not inherit the umask of the shell
    mounts, command = {}, []
    rest = iter(args[1:])
    entrypoint = ""
    for a in rest:
        if a == "-v":
            source, target = next(rest).removesuffix(":ro").rsplit(":", 1)
            mounts[target] = vols / source if source.startswith("xomtra_") else Path(source)
        elif a == "--entrypoint":
            entrypoint = next(rest)
        elif a in ("--network", "-e"):
            next(rest)
        elif not a.startswith("-"):
            command = [entrypoint, *rest]
    if "sync" in command:
        lake = vols / "xomtra_seaweedfs-data" / "bucket"
        ends = [lake if a.startswith("lake:") else mounts[a] for a in command[-2:]]
        files = sorted(p for p in ends[0].rglob("*") if p.is_file())
        for p in files[: len(files) // 2] if broken else files:
            to = ends[1] / p.relative_to(ends[0])
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, to)
        done()
    if broken:
        done()
    env = {**os.environ, "MV": str(mounts["/v"]), "MB": str(mounts["/b"])}
    if entrypoint == "tar":
        command = [a.replace("/b/", env["MB"] + "/") if a != "/v" else env["MV"] for a in command]
    else:
        command[-1] = command[-1].replace("/b/", '"$MB"/').replace("-C /v", '-C "$MV"')
    sys.exit(subprocess.run(command, env=env).returncode)
if words == "compose create":
    for v in ("secrets", "postgres-data", "seaweedfs-data", "caddy-data"):
        (vols / f"xomtra_{v}").mkdir(exist_ok=True)
    done()
if words == "compose ps -aq postgres":
    done("0123456789ab\n")
data = vols / "xomtra_postgres-data"
if "pg_dumpall" in args:
    done("GLOBALS of the roles\n")
if "pg_dump" in args:
    done("DUMP " + (data / args[-1]).read_text())
if "-Atc" in args:
    done("".join(f"{p.name}\n" for p in data.iterdir() if p.name != "ducklake"))
if "pg_restore" in args:
    text = sys.stdin.read()
    if not (text.startswith("DUMP ") and text.endswith(" END\n")):
        sys.exit("pg_restore: error: could not read from input file: end of file")
    if not broken:
        (data / text.split()[1]).write_text(text.removeprefix("DUMP "))
    done()
if "psql" in args:
    sys.stdin.read()
done()
"""


def block(heading: str) -> str:
    section = GUIDE.read_text(encoding="utf-8").split(f"\n{heading}\n", 1)[1]
    found = re.search(r"```bash\n(.*?)```", section, re.DOTALL)
    assert found
    return found[1]


class Machine:
    def __init__(self, root: Path, home: str = "home", shell: str = "bash") -> None:
        self.shell = shell
        self.home = root / home
        self.state = root / "state"
        self.vols = self.state / "vols"
        self.stack = self.home / "xomtra/deploy/compose"
        self.backups = self.home / "xomtra-backup"
        self.stack.mkdir(parents=True)
        self.vols.mkdir(parents=True)
        (self.state / "stack").write_text(f"{self.stack}\n")
        self.bin = root / "bin"
        self.bin.mkdir()
        (self.bin / "docker").write_text(f"#!{sys.executable} -S\n{DOCKER}")
        (self.bin / "docker").chmod(0o755)

    def install(self) -> Machine:
        files = {
            "secrets/seaweedfs.env": f"S3_SECRET_KEY={S3_SECRET}\n",
            "caddy-data/root.crt": "local CA\n",
            "postgres-data/audit": "audit tokens END\n",
            "postgres-data/sqlmesh": "sqlmesh state END\n",
            "postgres-data/ducklake": "ducklake catalog END\n",
            "seaweedfs-data/bucket/main/t/a.parquet": "a",
            "seaweedfs-data/bucket/main/t 1/part=ř ž/b#%&+'x.parquet": "b",
        }
        for name, text in files.items():
            path = self.vols / f"xomtra_{name}"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.env_file("BACKED_UP=1\n")
        return self

    def env_file(self, text: str) -> None:
        (self.stack / ".env").write_text(text)
        (self.stack / ".env").chmod(0o600)

    def wipe(self) -> None:
        shutil.rmtree(self.vols)
        self.vols.mkdir()
        self.env_file("PRESENT=1\n")

    def run(
        self, heading: str, date: str = "", fail_at: int = 0, umask: int = 0o022
    ) -> subprocess.CompletedProcess[str]:
        (self.state / "log").unlink(missing_ok=True)
        shell = shutil.which(self.shell)
        assert shell
        text = block(heading)
        return subprocess.run(  # noqa: S603
            [shell, "-c", text.replace("<date>", date) if date else text],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            umask=umask,
            env={
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "HOME": str(self.home),
                "STATE": str(self.state),
                "FAIL_AT": str(fail_at),
            },
        )

    def log(self) -> list[dict[str, list[str]]]:
        return [json.loads(x) for x in (self.state / "log").read_text().splitlines()]

    def calls(self) -> list[str]:
        if not (self.state / "log").exists():
            return []
        return [" ".join(x["args"]) for x in self.log()]

    def backup(self, heading: str) -> str:
        result = self.run(heading)
        assert result.returncode == 0, result.stderr
        assert "Backup in" in result.stdout  # what a failed backup must not say
        (made,) = self.backups.iterdir()
        return made.name

    def content(self) -> dict[str, str]:
        return tree(self.vols)


def tree(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): p.read_bytes().decode(errors="replace")
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def after(calls: list[str], step: int) -> list[str]:
    """What ran after that step; asking for the image of no container changes nothing."""
    return [c for c in calls[step:] if not c.startswith("inspect")]


def index(calls: list[str], part: str) -> int:
    return next(i for i, c in enumerate(calls) if part in c)


KINDS = [(HOT, RESTORE_HOT), (COLD, RESTORE_COLD)]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(("make", "restore"), KINDS)
def test_round_trip_in_a_home_with_an_unusual_name(
    tmp_path: Path, make: str, restore: str, shell: str
) -> None:
    machine = Machine(tmp_path, ODD_HOME, shell).install()
    before = machine.content()
    date = machine.backup(make)
    machine.wipe()
    result = machine.run(restore, date)
    assert result.returncode == 0, result.stderr
    assert machine.content() == before
    assert (machine.stack / ".env").read_text() == "BACKED_UP=1\n"
    (aside,) = machine.stack.glob(".env.before-restore*")
    assert aside.read_text() == "PRESENT=1\n"
    for path in (machine.stack / ".env", aside):
        assert path.stat().st_mode & 0o077 == 0, path.name
    assert machine.calls()[-1] == "compose up -d"


@pytest.mark.parametrize("umask", [0o000, 0o022])
@pytest.mark.parametrize("make", [HOT, COLD])
def test_backup_is_private_at_every_step(tmp_path: Path, make: str, umask: int) -> None:
    machine = Machine(tmp_path).install()
    # Left open by an earlier version of the guide.
    machine.backups.mkdir()
    machine.backups.chmod(0o777)
    result = machine.run(make, umask=umask)
    assert result.returncode == 0, result.stderr
    seen = [c["modes"] for c in machine.log() if len(c["modes"]) > 1]
    assert seen
    assert all(mode == "0o700" for modes in seen for mode in modes), seen
    (made,) = machine.backups.iterdir()
    for path in (machine.backups, made):
        assert path.stat().st_mode & 0o777 == 0o700, path.name
    for path in made.iterdir():
        # The lake files are written by a container; what keeps them private is `made`.
        assert path.stat().st_mode & 0o077 == 0, path.name


@pytest.mark.parametrize("make", [HOT, COLD])
def test_backup_that_fails_anywhere_never_says_it_is_there(tmp_path: Path, make: str) -> None:
    probe = Machine(tmp_path / "probe").install()
    probe.backup(make)
    steps = probe.calls()
    for step in range(1, len(steps) + 1):
        if make == COLD and step >= len(steps) - 1:
            continue  # the stop and start after the copy: the backup is there by then
        machine = Machine(tmp_path / str(step)).install()
        before = machine.content()
        result = machine.run(make, fail_at=step)
        calls = machine.calls()
        assert result.returncode != 0, steps[step - 1]
        assert "Backup in" not in result.stdout, steps[step - 1]
        assert machine.content() == before, steps[step - 1]
        # Nothing is copied after the failure; a stopped stack is started again.
        stopped = "compose stop" in calls
        later = [c for c in after(calls, step) if c != "compose stop"]
        assert later == (["compose up -d"] if stopped else []), steps[step - 1]


@pytest.mark.parametrize("make", [HOT, COLD])
def test_backup_only_reads_the_volumes(tmp_path: Path, make: str) -> None:
    machine = Machine(tmp_path).install()
    machine.backup(make)
    mounts = re.findall(r"-v (xomtra_\S+)", "\n".join(machine.calls()))
    assert mounts
    assert all(m.endswith(":ro") for m in mounts), mounts


def test_hot_backup_order(tmp_path: Path) -> None:
    machine = Machine(tmp_path).install()
    machine.backup(HOT)
    calls = machine.calls()
    dumps = [i for i, c in enumerate(calls) if "pg_dump " in c]
    assert "ducklake" in calls[dumps[-1]]
    assert len(dumps) == 3
    lake = index(calls, "sync lake:")
    assert dumps[-1] < lake < index(calls, "xomtra_secrets:/v:ro")
    assert "compose stop" not in calls


@pytest.mark.parametrize("heading", [HOT, RESTORE_HOT])
def test_keys_are_not_in_the_arguments_of_docker(tmp_path: Path, heading: str) -> None:
    # Arguments are visible to every user of the machine (ps) and stay in docker inspect.
    machine = Machine(tmp_path).install()
    date = machine.backup(HOT)
    if heading == RESTORE_HOT:
        machine.wipe()
        assert machine.run(RESTORE_HOT, date).returncode == 0
    assert any("sync" in c for c in machine.calls())
    assert S3_SECRET not in "\n".join(machine.calls())


@pytest.mark.parametrize(("make", "restore"), KINDS)
def test_keys_are_not_in_the_output(tmp_path: Path, make: str, restore: str) -> None:
    machine = Machine(tmp_path).install()
    machine.env_file("XOMTRA_HA_TOKEN=planted-ha-token\n")
    made = machine.run(make)
    (date,) = [p.name for p in machine.backups.iterdir()]
    machine.wipe()
    restored = machine.run(restore, date)
    assert (made.returncode, restored.returncode) == (0, 0)
    for result in (made, restored):
        assert S3_SECRET not in result.stdout + result.stderr
        assert "planted-ha-token" not in result.stdout + result.stderr


@pytest.mark.parametrize("left", VOLUMES)
@pytest.mark.parametrize(("make", "restore"), KINDS)
def test_restore_refuses_when_a_single_volume_is_left(
    tmp_path: Path, make: str, restore: str, left: str
) -> None:
    machine = Machine(tmp_path).install()
    date = machine.backup(make)
    machine.wipe()
    (machine.vols / f"xomtra_{left}").mkdir()
    (machine.vols / f"xomtra_{left}/newer").write_text("newer")
    before = tree(tmp_path / "home"), machine.content()
    result = machine.run(restore, date)
    assert result.returncode != 0
    assert "still here" in result.stderr
    assert (tree(tmp_path / "home"), machine.content()) == before
    (asked,) = machine.calls()
    assert asked.startswith("volume ls")


@pytest.mark.parametrize("wrong", ["other kind", "no such date", "", "empty directory"])
@pytest.mark.parametrize(("make", "restore"), KINDS)
def test_restore_without_its_backup_touches_nothing(
    tmp_path: Path, make: str, restore: str, wrong: str
) -> None:
    machine = Machine(tmp_path).install()
    other = machine.backup(COLD if make == HOT else HOT)
    (machine.backups / "empty").mkdir()
    machine.wipe()
    before = tree(tmp_path / "home")
    # "": pasted with <date> still in it.
    date = {"other kind": other, "no such date": "2000-01-01-0000", "": ""}.get(wrong, "empty")
    result = machine.run(restore, date)
    assert result.returncode != 0
    assert re.search(r"No (hot|cold) backup in", result.stderr)
    assert tree(tmp_path / "home") == before
    assert machine.content() == {}
    assert not any("compose" in c for c in machine.calls())


@pytest.mark.parametrize(("make", "restore"), KINDS)
def test_restore_that_fails_does_not_start_xomtra(tmp_path: Path, make: str, restore: str) -> None:
    probe = Machine(tmp_path / "probe").install()
    date = probe.backup(make)
    probe.wipe()
    assert probe.run(restore, date).returncode == 0
    steps = probe.calls()
    created = steps.index("compose create") + 1
    for step in range(created, len(steps) + 1):
        machine = Machine(tmp_path / str(step)).install()
        date = machine.backup(make)
        kept = tree(machine.backups)
        machine.wipe()
        result = machine.run(restore, date, fail_at=step)
        assert result.returncode != 0, steps[step - 1]
        assert after(machine.calls(), step) == [], steps[step - 1]
        assert tree(machine.backups) == kept, steps[step - 1]


@pytest.mark.parametrize(
    ("make", "restore", "name"),
    [(COLD, RESTORE_COLD, f"{v}.tgz") for v in VOLUMES]
    + [(HOT, RESTORE_HOT, n) for n in ("secrets.tgz", "caddy-data.tgz")]
    + [(HOT, RESTORE_HOT, f"{n}.dump") for n in ("audit", "sqlmesh", "ducklake")],
)
@pytest.mark.parametrize("damage", ["truncated", "empty"])
def test_restore_stops_at_a_damaged_file(
    tmp_path: Path, make: str, restore: str, name: str, damage: str
) -> None:
    machine = Machine(tmp_path).install()
    date = machine.backup(make)
    path = machine.backups / date / name
    path.write_bytes(path.read_bytes()[: path.stat().st_size // 2 if damage == "truncated" else 0])
    machine.wipe()
    result = machine.run(restore, date)
    assert result.returncode != 0
    # A hot restore needs the two stores to load the data; nothing else may run.
    started = {c for c in machine.calls() if re.match(r"compose (up|start|restart)", c)}
    assert started <= {"compose up -d --wait postgres seaweedfs"}


def test_hot_restore_order(tmp_path: Path) -> None:
    machine = Machine(tmp_path).install()
    date = machine.backup(HOT)
    machine.wipe()
    assert machine.run(RESTORE_HOT, date).returncode == 0
    calls = machine.calls()
    # The keys before the services that read them; no other service before the data.
    assert index(calls, "xzf /b/secrets.tgz") < index(calls, "compose up")
    assert index(calls, "compose up") < index(calls, "pg_restore") < index(calls, "sync /backup")
    starts = [c for c in calls if c.startswith("compose up")]
    assert starts == ["compose up -d --wait postgres seaweedfs", "compose up -d"]
    assert all("--exit-on-error" in c for c in calls if "pg_restore" in c)


# --- create-bucket.sh -------------------------------------------------------------------

WEED = r"""#!/bin/sh
read -r command
echo "$command" >> "$STATE/weed"
case "$command" in
  s3.bucket.list) [ -z "${LIST:-}" ] || printf '  %s\tsize:0\tlogical:0\tchunk:0\n' $LIST ;;
esac
[ "$command" = s3.bucket.list ] || exit "${CREATE:-0}"
"""


def create_bucket(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    (tmp_path / "weed").unlink(missing_ok=True)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "weed").write_text(WEED)
    (stubs / "weed").chmod(0o755)
    result = subprocess.run(  # noqa: S603
        ["/bin/sh", str(CREATE_BUCKET)],
        cwd=tmp_path,
        env={
            "PATH": f"{stubs}:{os.environ['PATH']}",
            "STATE": str(tmp_path),
            "RETRY_DELAY": "0",
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    log = tmp_path / "weed"
    return result, log.read_text().splitlines() if log.exists() else []


def test_no_create_when_the_bucket_is_listed(tmp_path: Path) -> None:
    result, asked = create_bucket(tmp_path, S3_BUCKET="lake", LIST="other lake")
    assert result.returncode == 0
    assert asked == ["s3.bucket.list"]


def test_another_bucket_is_not_taken_for_it(tmp_path: Path) -> None:
    result, asked = create_bucket(tmp_path, S3_BUCKET="lake", LIST="lakes biglake")
    assert result.stdout == "bucket lake created\n"
    assert asked == ["s3.bucket.list", "s3.bucket.create -name lake"]


def test_gives_up_after_ten_attempts_and_fails(tmp_path: Path) -> None:
    # Compose starts nothing else after a failure of this service, so it must be one.
    result, asked = create_bucket(tmp_path, S3_BUCKET="lake", CREATE="1")
    assert result.returncode == 1
    assert "created" not in result.stdout
    assert asked == ["s3.bucket.list", "s3.bucket.create -name lake"] * 10


@pytest.mark.parametrize("env", [{}, {"S3_BUCKET": ""}])
def test_no_bucket_name_is_an_error(tmp_path: Path, env: dict[str, str]) -> None:
    result, asked = create_bucket(tmp_path, **env)
    assert result.returncode != 0
    assert asked == []


def test_the_name_is_not_run_by_the_shell(tmp_path: Path) -> None:
    name = "x$(touch hit)`touch hit`;touch hit"
    _, asked = create_bucket(tmp_path, S3_BUCKET=name)
    assert not (tmp_path / "hit").exists()
    assert asked[-1] == f"s3.bucket.create -name {name}"
