"""Independent negative tests of ADR 107 point 5 (finding S2): in Docker compose MCP and
the admin GUI run as their own uid and each secret file belongs only to its service.

Written by another session than the code (ADR 104 point 3). The static tests run
everywhere; the tests marked ``root`` check the real kernel (owners, modes and the
capabilities of the secrets-init container emulated with ``setpriv``) and run only as
root, so the unprivileged CI job skips them.

Open findings are strict xfail with their severity; when one is fixed the test passes,
fails as XPASS and the marker goes in the same pull request.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from hacore import secretstore as ss

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "deploy/compose/compose.yaml"
UPGRADE = ROOT / "scripts/ci/upgrade-compose.sh"
MCP_DOCKERFILE = ROOT / "services/mcp-server/Dockerfile"

# Values the MCP server must not get, as master keys of secretstore (ADR 098, 107).
NOT_FOR_MCP = {
    "XOMTRA_SETTINGS_KEY",
    "XOMTRA_ADMIN_SESSION_KEY",
    "AUDIT_ADMIN_PG_PASSWORD",
    "OPS_PG_PASSWORD",
    "POSTGRES_PASSWORD",
}

root = pytest.mark.skipif(
    os.geteuid() != 0 or shutil.which("setpriv") is None,
    reason="needs root and setpriv (real owners and capabilities)",
)


# ---- helpers ---------------------------------------------------------------------------


def _services() -> dict[str, dict[str, Any]]:
    services: dict[str, dict[str, Any]] = yaml.safe_load(COMPOSE.read_text())["services"]
    return services


def _mounts(service: dict[str, Any]) -> dict[str, str]:
    """target -> source of the service's volumes (short and long syntax)."""
    out: dict[str, str] = {}
    for v in service.get("volumes", []) or []:
        if isinstance(v, dict):
            out[str(v["target"]).rstrip("/")] = str(v.get("source", ""))
        else:
            parts = str(v).split(":")
            if len(parts) > 1:
                out[parts[1].rstrip("/")] = parts[0]
    return out


def _dockerfile_uid(path: Path) -> int:
    users = re.findall(r"^USER\s+(\d+)", path.read_text(), re.MULTILINE)
    assert users, path
    return int(users[-1])


def _effective_uid(service: dict[str, Any]) -> int | None:
    """The uid a service of the xomtra images runs as; None for third-party images."""
    if "user" in service:
        return int(str(service["user"]).split(":")[0])
    image = str(service.get("image", ""))
    if "XOMTRA_CADDY" in image:
        return _dockerfile_uid(ROOT / "deploy/caddy/Dockerfile")
    if "XOMTRA_MCP" in image:
        return _dockerfile_uid(MCP_DOCKERFILE)
    if "XOMTRA_INGEST" in image:
        return _dockerfile_uid(ROOT / "services/ingest/Dockerfile")
    return None


def _consumer(name: str) -> ss.Consumer:
    return next(c for c in ss.CONSUMERS if c.name == name)


def _as(uid: int, *cmd: str) -> subprocess.CompletedProcess[str]:
    """Runs cmd as an unprivileged uid without any capability."""
    return subprocess.run(  # noqa: S603 - fixed test command
        [  # noqa: S607
            "setpriv",
            f"--reuid={uid}",
            f"--regid={uid}",
            "--clear-groups",
            "--inh-caps=-all",
            "--bounding-set=-all",
            *cmd,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _as_secrets_init(code: str, *caps: str) -> subprocess.CompletedProcess[str]:
    """Runs Python as root with only the given capabilities, like the secrets-init
    container (cap_drop ALL + cap_add)."""
    bounding = ",".join(["-all", *(f"+{c}" for c in caps)])
    return subprocess.run(  # noqa: S603 - fixed test command
        ["setpriv", f"--bounding-set={bounding}", "--inh-caps=-all", sys.executable, "-c", code],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def world() -> Iterator[Path]:
    """A directory every uid may traverse (pytest's tmp_path is 0700 under root)."""
    path = Path(tempfile.mkdtemp(prefix="xomtra-uid-", dir="/tmp"))
    path.chmod(0o755)
    yield path
    shutil.rmtree(path, ignore_errors=True)


# ---- static: compose, secretstore and images agree ------------------------------------


# Third-party images that mount the secrets volume without `user:`; they start as root
# (postgres drops to 999 itself). Any other service whose uid cannot be determined fails.
THIRD_PARTY = {"postgres": "postgres:", "seaweedfs": "chrislusf/seaweedfs:"}


def test_no_other_service_runs_as_the_uid_of_mcp_or_admin() -> None:
    """Every service that mounts the secrets volume: only `mcp` has UID_MCP and only
    `admin` has UID_ADMIN. A service whose uid is unknown (new image, no `user:`) fails
    unless it is one of the listed third-party images."""
    seen: dict[int, set[str]] = {}
    for name, service in _services().items():
        if "secrets" not in _mounts(service).values():
            continue
        uid = _effective_uid(service)
        if uid is None:
            assert name in THIRD_PARTY, f"{name}: mounts secrets, uid unknown"
            assert str(service.get("image", "")).startswith(THIRD_PARTY[name]), name
            continue
        seen.setdefault(uid, set()).add(name)
    assert seen.get(ss.UID_MCP) == {"mcp"}
    assert seen.get(ss.UID_ADMIN) == {"admin"}


def test_the_uid_of_mcp_owns_only_mcp_env_and_no_forbidden_value() -> None:
    owned = [c for c in ss.CONSUMERS if c.uid == ss.UID_MCP]
    assert [c.name for c in owned] == ["mcp"]
    assert not set(owned[0].values.values()) & NOT_FOR_MCP
    # postgres.password and master.env belong to other uids.
    assert ss.UID_MCP not in {ss.UID_POSTGRES, ss.UID_ROOT}


def test_no_image_defines_the_new_uids_for_another_user() -> None:
    """10003 and 10004 are only the users xomtra-mcp and xomtra-admin of the MCP image;
    the add-on defines only xomtra-mcp (ADR 107 point 3, its admin GUI runs as the
    worker); no other Dockerfile of the repository runs as or creates them."""
    for dockerfile in ROOT.glob("**/Dockerfile"):
        if ".venv" in dockerfile.parts or "node_modules" in dockerfile.parts:
            continue
        text = dockerfile.read_text()
        for uid in (ss.UID_MCP, ss.UID_ADMIN):
            if dockerfile == ROOT / "addon/xomtra/Dockerfile" and uid == ss.UID_MCP:
                assert re.findall(rf"--uid {uid} --gid (\S+)", text) == ["xomtra-mcp"]
            elif dockerfile == MCP_DOCKERFILE:
                users = re.findall(rf"--uid {uid} --gid (\S+)", text)
                assert users == [{ss.UID_MCP: "xomtra-mcp", ss.UID_ADMIN: "xomtra-admin"}[uid]]
            else:
                assert not re.search(rf"\b{uid}\b", text), (dockerfile, uid)


def test_owned_volumes_match_compose() -> None:
    """Each volume secrets-init migrates (OWNED_VOLUMES) is mounted there, and the only
    other service that mounts it runs as the owner secrets-init gives it."""
    services = _services()
    init_mounts = _mounts(services["secrets-init"])
    assert ss.OWNED_VOLUMES
    for path, owner in ss.OWNED_VOLUMES.items():
        volume = init_mounts[str(path)]
        users = {
            name: _effective_uid(s)
            for name, s in services.items()
            if name != "secrets-init" and volume in _mounts(s).values()
        }
        assert set(users.values()) == {owner}, (volume, users)


def test_secrets_init_gets_only_the_capabilities_it_needs() -> None:
    init = _services()["secrets-init"]
    assert init["cap_drop"] == ["ALL"]
    assert set(init["cap_add"]) == {"CHOWN", "FOWNER", "DAC_OVERRIDE"}
    # DAC_READ_SEARCH would allow open_by_handle_at (escape from the volume).
    assert "DAC_READ_SEARCH" not in init["cap_add"]
    assert init.get("read_only") is True
    # It must not mount a volume of a service that is not in OWNED_VOLUMES.
    assert set(_mounts(init)) == {"/secrets", *(str(p) for p in ss.OWNED_VOLUMES)}


def test_upgrade_test_checks_the_uids_of_secretstore() -> None:
    """upgrade-compose.sh (N-1 -> N) asserts the uids secretstore writes the files for."""
    script = UPGRADE.read_text()
    assert f'dc exec -T mcp id -u)" = {ss.UID_MCP}' in script
    assert f'dc exec -T admin id -u)" = {ss.UID_ADMIN}' in script
    assert "! test -r /secrets/admin.env" in script
    assert "! test -r /secrets/ingest.env" in script


def test_mcp_data_keeps_the_owner_secrets_init_gave_it() -> None:
    """Docker copies the owner of the image's /data onto an empty volume when a new
    container starts (after secrets-init ran). With /data of the image owned by 10001 a
    new installation, or an N-1 one whose MCP never spilled, ended with mcp-data owned by
    10001 and MCP unable to spill (reproduced with Docker 29 on the first head of #159).
    The image's /data must belong to UID_MCP, or the mount must use nocopy."""
    mcp = _services()["mcp"]
    nocopy = any(
        isinstance(v, dict)
        and str(v.get("target", "")).rstrip("/") == "/data"
        and (v.get("volume") or {}).get("nocopy") is True
        for v in mcp.get("volumes", [])
    )
    text = MCP_DOCKERFILE.read_text()
    owners = re.findall(r"chown (\S+?):\S+ /data\b", text)
    image_owner_is_mcp = owners == ["xomtra-mcp"] or owners == [str(ss.UID_MCP)]
    assert nocopy or image_owner_is_mcp, owners


# ---- kernel: the files secrets-init writes ---------------------------------------------

CAPS = ("chown", "fowner", "dac_override")  # cap_add of secrets-init


@root
def test_mcp_and_admin_read_only_their_own_file(world: Path) -> None:
    secrets = world / "secrets"
    ss.init(secrets, env={}, detected=None)
    files = sorted(p.name for p in secrets.iterdir())
    assert {"mcp.env", "admin.env", "ingest.env", "master.env", "postgres.password"} <= set(files)
    for uid, own in ((ss.UID_MCP, "mcp.env"), (ss.UID_ADMIN, "admin.env")):
        readable = [f for f in files if _as(uid, "cat", str(secrets / f)).returncode == 0]
        assert readable == [own], uid
        # Nor can it replace a file: the directory belongs to root.
        assert _as(uid, "touch", str(secrets / "new")).returncode != 0
        assert _as(uid, "mv", str(secrets / own), str(secrets / "x")).returncode != 0
    settings_key = ss.parse((secrets / "master.env").read_text())["XOMTRA_SETTINGS_KEY"]
    assert settings_key not in (secrets / "mcp.env").read_text()


@root
def test_upgrade_from_uid_10001_with_the_capabilities_of_the_container(world: Path) -> None:
    """A 0.12.1 volume (mcp.env and admin.env owned by 10001, mode 0400) is corrected by
    the new secrets-init with only the capabilities of its container."""
    secrets = world / "secrets"
    master = ss.init(secrets, env={}, detected=None)
    for name in ("mcp.env", "admin.env"):
        os.chown(secrets / name, ss.UID_XOMTRA, ss.UID_XOMTRA)
    run = _as_secrets_init(
        f"from pathlib import Path; from hacore import secretstore as ss; "
        f"ss.init(Path({str(secrets)!r}), env={{}}, detected=None)",
        *CAPS,
    )
    assert run.returncode == 0, run.stderr
    assert secrets.joinpath("mcp.env").stat().st_uid == ss.UID_MCP
    assert secrets.joinpath("admin.env").stat().st_uid == ss.UID_ADMIN
    assert ss.parse((secrets / "master.env").read_text()) == master  # nothing regenerated
    assert _as(ss.UID_XOMTRA, "cat", str(secrets / "admin.env")).returncode != 0
    assert _as(ss.UID_MCP, "cat", str(secrets / "ingest.env")).returncode != 0


# ---- kernel: migration of mcp-data -------------------------------------------------------


def _old_mcp_data(volume: Path) -> list[Path]:
    """An mcp-data volume of 0.12.1: owned by 10001, directories only for their owner."""
    (volume / "duckdb-tmp" / "nested").mkdir(parents=True)
    paths = [
        volume,
        volume / "duckdb-tmp",
        volume / "duckdb-tmp" / "nested",
        volume / "duckdb-tmp" / "nested" / "spill.tmp",
        volume / "clients.json",
    ]
    for p in paths[3:]:
        p.write_text("x")
    for p in reversed(paths):
        os.chown(p, ss.UID_XOMTRA, ss.UID_XOMTRA)
        p.chmod(0o700 if p.is_dir() else 0o600)
    return paths


_OWN = (
    "from pathlib import Path; from hacore import secretstore as ss; "
    "print(len(ss.own_volumes({{Path({v!r}): ss.UID_MCP}})))"
)


@root
def test_own_volumes_migrates_a_private_tree_with_the_container_capabilities(
    world: Path,
) -> None:
    volume = world / "mcp-data"
    paths = _old_mcp_data(volume)
    run = _as_secrets_init(_OWN.format(v=str(volume)), *CAPS)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == str(len(paths))
    assert {(p.lstat().st_uid, p.lstat().st_gid) for p in paths} == {(ss.UID_MCP, ss.UID_MCP)}
    # The modes stay; MCP can write again and the old uid can no longer read.
    assert stat.S_IMODE(volume.stat().st_mode) == 0o700
    assert _as(ss.UID_MCP, "touch", str(volume / "duckdb-tmp" / "new")).returncode == 0
    assert _as(ss.UID_XOMTRA, "ls", str(volume)).returncode != 0
    # A clean restart changes nothing (ADR 107 condition 9).
    again = _as_secrets_init(_OWN.format(v=str(volume)), *CAPS)
    assert again.stdout.strip() == "0"


@root
def test_own_volumes_fails_loudly_without_dac_override(world: Path) -> None:
    """Control: without the capability secrets-init cannot list the old 0700 tree and
    must fail (nothing starts) instead of migrating only part of it."""
    volume = world / "mcp-data"
    _old_mcp_data(volume)
    run = _as_secrets_init(_OWN.format(v=str(volume)), "chown", "fowner")
    assert run.returncode != 0
    assert "PermissionError" in run.stderr
    assert (volume / "duckdb-tmp" / "nested").lstat().st_uid == ss.UID_XOMTRA


@root
def test_own_volumes_does_not_follow_links_out_of_the_volume(world: Path) -> None:
    """MCP (owner of /data) plants links to the secret files; secrets-init, which has
    the secrets volume mounted read-write, must not give their targets to MCP."""
    secrets = world / "secrets"
    ss.init(secrets, env={}, detected=None)
    volume = world / "mcp-data"
    volume.mkdir()
    (volume / "file-link").symlink_to(secrets / "admin.env")
    (volume / "dir-link").symlink_to(secrets, target_is_directory=True)
    # Links left by the old uid, so the migration does touch them.
    for p in (volume, volume / "file-link", volume / "dir-link"):
        os.lchown(p, ss.UID_XOMTRA, ss.UID_XOMTRA)
    assert len(ss.own_volumes({volume: ss.UID_MCP})) == 3
    assert (volume / "file-link").lstat().st_uid == ss.UID_MCP
    assert (secrets / "admin.env").stat().st_uid == ss.UID_ADMIN
    assert (secrets / "ingest.env").stat().st_uid == ss.UID_XOMTRA
    assert _as(ss.UID_MCP, "cat", str(volume / "file-link")).returncode != 0
    assert _as(ss.UID_MCP, "cat", str(volume / "dir-link" / "admin.env")).returncode != 0


# A compromised MCP swaps a directory of its volume for a link to /secrets in a loop
# while secrets-init walks the volume (every `docker compose up` while mcp keeps
# running, e.g. the start of an upgrade). Many files widen the window.
_ATTACKER = """
import os, sys, time
os.chdir(sys.argv[1])
os.mkdir("pad")
for i in range(5000):
    open(f"pad/f{i}", "w").close()
os.mkdir("zz_real")
open("zz_real/admin.env", "w").close()
os.symlink(sys.argv[2], "zz_link")
print("ready", flush=True)
end = time.monotonic() + float(sys.argv[3])
while time.monotonic() < end:
    os.rename("zz_real", "zz"); os.rename("zz", "zz_real")
    os.rename("zz_link", "zz"); os.rename("zz", "zz_link")
"""


@root
def test_own_volumes_resists_a_directory_swapped_for_a_symlink(world: Path) -> None:
    """Finding U1 of the first head of #159 (list with rglob, then lchown by path: a
    swapped directory led secrets-init into /secrets and gave admin.env to MCP; the
    exploit worked in Docker on the 12th run of secrets-init). Since the walk uses
    directory descriptors (os.fwalk) it must hold for every walk. A race, so the test is
    probabilistic: it caught the old walk in about 2 of 3 runs, never the new one."""
    secrets = world / "secrets"
    ss.init(secrets, env={}, detected=None)
    volume = world / "mcp-data"
    volume.mkdir()
    os.chown(volume, ss.UID_MCP, ss.UID_MCP)
    attacker = subprocess.Popen(  # noqa: S603 - fixed test command
        [  # noqa: S607
            "setpriv",
            f"--reuid={ss.UID_MCP}",
            f"--regid={ss.UID_MCP}",
            "--clear-groups",
            "--inh-caps=-all",
            "--bounding-set=-all",
            # Only stdlib: the system Python, since uid 10003 may not reach the venv
            # under the CI runner's home directory.
            shutil.which("python3", path="/usr/bin:/usr/local/bin") or sys.executable,
            "-c",
            _ATTACKER,
            str(volume),
            str(secrets),
            "20",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert attacker.stdout is not None
        assert attacker.stdout.readline().strip() == "ready"
        for _ in range(150):
            # The renames also hit finding U3 (a vanished directory); that is tested
            # below, here only the owners count.
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                ss.own_volumes({volume: ss.UID_MCP})
            assert (secrets / "admin.env").stat().st_uid == ss.UID_ADMIN
            assert (secrets / "ingest.env").stat().st_uid == ss.UID_XOMTRA
    finally:
        attacker.kill()
        attacker.wait()


@root
def test_own_volumes_does_not_descend_into_a_directory_swapped_for_a_symlink(
    world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deterministic companion of the race test: right after the walk listed `d` (a
    directory), MCP replaces it with a link to /secrets before the walk descends."""
    secrets = world / "secrets"
    ss.init(secrets, env={}, detected=None)
    volume = world / "mcp-data"
    (volume / "d").mkdir(parents=True)
    (volume / "d" / "admin.env").write_text("planted")
    os.chown(volume, ss.UID_XOMTRA, ss.UID_XOMTRA)
    real_ids = ss._ids
    swapped: list[str] = []

    def ids(name: str | Path, dir_fd: int | None = None) -> tuple[int, int]:
        if name == "d" and dir_fd is not None and not swapped:
            os.unlink("d/admin.env", dir_fd=dir_fd)
            os.rmdir(name, dir_fd=dir_fd)
            os.symlink(str(secrets), name, dir_fd=dir_fd)
            swapped.append(str(name))
        return real_ids(name, dir_fd)

    monkeypatch.setattr(ss, "_ids", ids)
    ss.own_volumes({volume: ss.UID_MCP})
    assert swapped  # the hook fired
    assert (secrets / "admin.env").stat().st_uid == ss.UID_ADMIN
    assert (secrets / "ingest.env").stat().st_uid == ss.UID_XOMTRA


@root
@pytest.mark.parametrize("swap", ["removed", "file"])
def test_own_volumes_survives_a_directory_that_disappears(
    world: Path, monkeypatch: pytest.MonkeyPatch, swap: str
) -> None:
    """Finding U3 (low), fixed in #159 bab154c: was a strict xfail here."""
    volume = world / "mcp-data"
    _old_mcp_data(volume)
    (volume / "gone").mkdir()
    real_ids = ss._ids

    def ids(name: str | Path, dir_fd: int | None = None) -> tuple[int, int]:
        if name == "gone" and dir_fd is not None:  # right after the listing
            os.rmdir(name, dir_fd=dir_fd)
            if swap == "file":
                os.close(os.open(name, os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=dir_fd))
        return real_ids(name, dir_fd)

    monkeypatch.setattr(ss, "_ids", ids)
    ss.own_volumes({volume: ss.UID_MCP})


@root
@pytest.mark.parametrize("swap", ["removed", "file"])
def test_own_volumes_migrates_the_rest_after_a_directory_vanishes(
    world: Path, monkeypatch: pytest.MonkeyPatch, swap: str
) -> None:
    """Independent check of the U3 fix: the vanished path is skipped but nothing else
    is left with the old owner, and a directory turned into a file is migrated too."""
    volume = world / "mcp-data"
    paths = _old_mcp_data(volume)
    (volume / "gone").mkdir()
    os.chown(volume / "gone", ss.UID_XOMTRA, ss.UID_XOMTRA)
    real_ids = ss._ids
    fired: list[str] = []

    def ids(name: str | Path, dir_fd: int | None = None) -> tuple[int, int]:
        if name == "gone" and dir_fd is not None and not fired:  # once, after listing
            fired.append(swap)
            os.rmdir(name, dir_fd=dir_fd)
            if swap == "file":
                os.close(os.open(name, os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=dir_fd))
                os.chown(name, ss.UID_XOMTRA, ss.UID_XOMTRA, dir_fd=dir_fd)
        return real_ids(name, dir_fd)

    monkeypatch.setattr(ss, "_ids", ids)
    ss.own_volumes({volume: ss.UID_MCP})
    assert fired
    left = [*paths, *([volume / "gone"] if swap == "file" else [])]
    assert {(p.lstat().st_uid, p.lstat().st_gid) for p in left} == {(ss.UID_MCP, ss.UID_MCP)}
    assert (volume / "gone").exists() is (swap == "file")


@root
def test_own_volumes_gives_up_when_the_tree_never_settles(
    world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry is bounded: a tree that changes under every walk (a compromised MCP in
    a loop) ends secrets-init with an error after a few attempts, not in an endless loop
    and not with a silent partial migration."""
    volume = world / "mcp-data"
    _old_mcp_data(volume)
    real_ids = ss._ids
    walks: list[int] = []

    def ids(name: str | Path, dir_fd: int | None = None) -> tuple[int, int]:
        if dir_fd is None:  # the volume's root: a new walk starts, "gone" is a directory
            walks.append(1)
            with contextlib.suppress(FileNotFoundError):
                (volume / "gone").unlink()
            (volume / "gone").mkdir(exist_ok=True)
        elif name == "gone":  # right after the listing it becomes a file
            os.rmdir(name, dir_fd=dir_fd)
            os.close(os.open(name, os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=dir_fd))
        return real_ids(name, dir_fd)

    monkeypatch.setattr(ss, "_ids", ids)
    with pytest.raises(NotADirectoryError):
        ss.own_volumes({volume: ss.UID_MCP})
    assert 1 < len(walks) <= 5
