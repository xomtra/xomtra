"""Independent negative tests of ADR 107 point 3: in the Home Assistant add-on the MCP
server runs as its own user, without the Supervisor's token and the secrets of the
other services, and cannot write the lake.

Written by another session than the code (ADR 104 point 3). The static tests run
everywhere; the tests marked ``root`` run the real init steps of ``init-xomtra`` and the
reads of the services with real owners (``setpriv``) and run only as root, so the
unprivileged CI job skips them. The image itself (s6 without ``S6_KEEP_ENV``,
``/proc/<pid>/environ``) is checked by ``addon/xomtra/smoke-test.sh`` in CI.

Open findings are strict xfail with their severity; when one is fixed the test passes,
fails as XPASS and the marker goes in the same pull request.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from hacore import secretstore as ss

ROOT = Path(__file__).resolve().parents[3]
ADDON = ROOT / "addon/xomtra"
S6 = ADDON / "rootfs/etc/s6-overlay"
INIT_XOMTRA = S6 / "scripts/init-xomtra"
XOMTRA_ENV = ADDON / "rootfs/usr/local/bin/xomtra-env"
DOCKERFILE = ADDON / "Dockerfile"

UID_WORKER, UID_MCP, UID_ADMIN = ss.UID_XOMTRA, ss.UID_MCP, ss.UID_ADMIN

# Master keys of the add-on's secrets.env the MCP server must not get (ADR 098, 107).
NOT_FOR_MCP = {
    "POSTGRES_PASSWORD",
    "OPS_PG_PASSWORD",
    "AUDIT_ADMIN_PG_PASSWORD",
    "XOMTRA_ADMIN_SESSION_KEY",
    "XOMTRA_SETTINGS_KEY",
}
# The keys init-xomtra generates, plus the settings key a later version may add.
ADDON_MASTER = {
    k: f"value-of-{k.lower()}"
    for k in (
        "POSTGRES_PASSWORD",
        "DUCKLAKE_PG_PASSWORD",
        "OPS_PG_PASSWORD",
        "AUDIT_PG_PASSWORD",
        "AUDIT_ADMIN_PG_PASSWORD",
        "XOMTRA_JWT_SIGNING_KEY",
        "XOMTRA_ADMIN_SESSION_KEY",
        "XOMTRA_SETTINGS_KEY",
    )
}

root = pytest.mark.skipif(
    os.geteuid() != 0 or shutil.which("setpriv") is None,
    reason="needs root and setpriv (real owners)",
)


# ---- helpers ---------------------------------------------------------------------------


def _run_script(service: str) -> str:
    return (S6 / "s6-rc.d" / service / "run").read_text()


def _as(uid: int, *cmd: str, groups: tuple[int, ...] = ()) -> subprocess.CompletedProcess[str]:
    """Runs cmd as an unprivileged uid without any capability (as s6-setuidgid does)."""
    group_args = [f"--groups={','.join(map(str, groups))}"] if groups else ["--clear-groups"]
    return subprocess.run(  # noqa: S603 - fixed test command
        [  # noqa: S607
            "setpriv",
            f"--reuid={uid}",
            f"--regid={uid}",
            *group_args,
            "--inh-caps=-all",
            "--bounding-set=-all",
            *cmd,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _can_read(uid: int, path: Path, groups: tuple[int, ...] = ()) -> bool:
    code = "import sys; open(sys.argv[1], 'rb').read()"
    return _as(uid, sys.executable, "-c", code, str(path), groups=groups).returncode == 0


def _can_create_in(uid: int, directory: Path, groups: tuple[int, ...] = ()) -> bool:
    code = "import sys, pathlib; pathlib.Path(sys.argv[1], 'probe').write_text('x')"
    return _as(uid, sys.executable, "-c", code, str(directory), groups=groups).returncode == 0


def _data_section() -> str:
    """The part of init-xomtra that lays out /data (from ``chmod 0711 /data`` to the
    ``find`` over the lake), with the users as numbers so it runs without the image."""
    text = INIT_XOMTRA.read_text()
    match = re.search(r"^chmod 0711 /data$.*?^find /data/lake .*?$", text, re.M | re.S)
    assert match, "init-xomtra changed: update the harness of this test"
    section = match.group(0)
    for name, uid in (("xomtra-admin", UID_ADMIN), ("xomtra-mcp", UID_MCP), ("xomtra", UID_WORKER)):
        section = section.replace(f"{name}:{name}", f"{uid}:{uid}")
    assert not re.search(r"xomtra(-mcp|-admin)?:", section), section
    return section


def _run_init(world: Path) -> None:
    """Runs the /data section of init-xomtra (as root, as s6 does) on ``world/data``."""
    script = "umask 077\n" + _data_section().replace("/data", f"{world}/data")
    subprocess.run(["sh", "-eu", "-c", script], check=True)  # noqa: S603, S607


@pytest.fixture
def world() -> Iterator[Path]:
    """A directory every uid may traverse (pytest's tmp_path is 0700 under root)."""
    path = Path(tempfile.mkdtemp(prefix="xomtra-addon-", dir="/tmp"))
    path.chmod(0o755)
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _n1_data(world: Path) -> Path:
    """/data of an installation before 0.13: everything of the services owned by the
    worker's uid, FastMCP's state in the worker's home, the root-only secrets.env."""
    data = world / "data"
    (data / "home/fastmcp").mkdir(parents=True)
    (data / "lake/main/states").mkdir(parents=True)
    (data / "home/fastmcp/oauth.json").write_text("{}")
    (data / "lake/main/states/part-0.parquet").write_bytes(b"PAR1")
    for path in [data / "home", data / "lake", *data.joinpath("home").rglob("*")]:
        os.lchown(path, UID_WORKER, UID_WORKER)
    for path in data.joinpath("lake").rglob("*"):
        os.lchown(path, UID_WORKER, UID_WORKER)
    (data / "secrets.env").write_text(ss.render(ADDON_MASTER))
    (data / "secrets.env").chmod(0o600)
    return data


# ---- static: run scripts, environment and image ----------------------------------------


def test_mcp_run_script_takes_nothing_from_the_container_or_secrets_env() -> None:
    run = _run_script("mcp")
    for forbidden in (
        "SUPERVISOR_TOKEN",
        "XOMTRA_HA_TOKEN",
        "container_env",
        "secrets.env",
        "with-contenv",
        "ingest.env",
        "admin.env",
    ):
        assert forbidden not in run, forbidden
    assert "XOMTRA_SECRETS_FILE=/run/xomtra-secrets/mcp.env" in run
    assert re.search(r"^exec s6-setuidgid xomtra-mcp xomtra-mcp$", run, re.M)


def test_common_environment_holds_no_secret() -> None:
    """xomtra-env is sourced by every run script, MCP included: it must not read a secret
    nor export the container's token."""
    env = XOMTRA_ENV.read_text()
    code = "\n".join(line for line in env.splitlines() if not line.lstrip().startswith("#"))
    assert "secrets.env" not in code
    assert "SUPERVISOR_TOKEN" not in code
    assert not re.search(r"(PASSWORD|_KEY|_TOKEN)=", code), "a secret in the common environment"


def test_no_service_keeps_the_container_environment() -> None:
    for path in [DOCKERFILE, *S6.rglob("*")]:
        if path.is_file():
            text = path.read_text(errors="replace")
            code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
            assert not any("S6_KEEP_ENV" in line for line in code), path


def test_only_worker_and_admin_take_the_supervisor_token() -> None:
    takers = {
        d.name
        for d in (S6 / "s6-rc.d").iterdir()
        if (d / "run").is_file() and "SUPERVISOR_TOKEN" in (d / "run").read_text()
    }
    assert takers == {"worker", "admin"}


def test_mcp_user_is_in_no_group_of_the_lake() -> None:
    """The lake is group xomtra 2775: a supplementary group would give MCP write access."""
    text = DOCKERFILE.read_text().replace("\\\n", " ")
    useradd = re.search(r"useradd [^&]*\bxomtra-mcp\s*(?:&&|$)", text, re.M)
    assert useradd, "useradd of xomtra-mcp not found"
    assert "--groups" not in useradd.group(0)
    assert " -G" not in useradd.group(0)
    assert "--gid xomtra-mcp" in useradd.group(0)


def test_secrets_are_split_before_any_service_starts() -> None:
    """mcp -> init-databases -> postgres -> init-xomtra: the files per service exist and
    the container environment is root's before MCP runs."""
    rc = S6 / "s6-rc.d"
    chain, node = [], "mcp"
    while node != "init-xomtra":
        deps = sorted(p.name for p in (rc / node / "dependencies.d").iterdir())
        assert deps, f"{node} has no dependency"
        node = deps[0]
        chain.append(node)
        assert len(chain) < 10
    init = INIT_XOMTRA.read_text()
    assert init.index("secrets_init addon") < init.index("PGDATA=")
    assert "chmod 0700 /run/s6/container_environment" in init


def test_addon_mcp_file_has_no_value_of_the_others(tmp_path: Path) -> None:
    master = tmp_path / "secrets.env"
    master.write_text(ss.render(ADDON_MASTER))
    ss.addon(master, tmp_path / "run")
    mcp = ss.parse((tmp_path / "run/mcp.env").read_text())
    forbidden = {ADDON_MASTER[k] for k in NOT_FOR_MCP}
    assert not forbidden & set(mcp.values()), mcp
    assert stat.S_IMODE((tmp_path / "run/mcp.env").stat().st_mode) == 0o400
    assert stat.S_IMODE((tmp_path / "run").stat().st_mode) == 0o711


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="finding N171-2 (low): init-xomtra runs `chown -R` over /data/mcp and "
    "/data/admin, which their service can write; a hard link there gives the service the "
    "file it points to (see test_migration_does_not_give_mcp_a_hard_linked_lake_file)",
)
def test_init_does_not_chown_recursively_what_a_service_can_write() -> None:
    init = INIT_XOMTRA.read_text()
    assert not re.search(r"chown -R\S* .* /data/(mcp|admin)\b", init)


# ---- the refusal at start (R5) ---------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file; see the root variant")
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="finding N171-1 (medium): readable_foreign_files lists the directory; the "
    "add-on's /run/xomtra-secrets is 0711, so MCP cannot list it and the check is empty "
    "even when admin.env is readable",
)
def test_refusal_sees_a_readable_foreign_file_in_a_directory_it_cannot_list(
    tmp_path: Path,
) -> None:
    secrets = tmp_path / "xomtra-secrets"
    secrets.mkdir()
    (secrets / "mcp.env").write_text("XOMTRA_JWT_SIGNING_KEY=x\n")
    (secrets / "admin.env").write_text("XOMTRA_ADMIN_SESSION_KEY=leaked\n")
    secrets.chmod(0o311)  # like 0711 for "other": search, no listing
    try:
        assert os.access(secrets / "admin.env", os.R_OK)
        found = ss.readable_foreign_files({ss.ENV_VAR: str(secrets / "mcp.env")})
    finally:
        secrets.chmod(0o755)
    assert secrets / "admin.env" in found


@root
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="finding N171-1 (medium): in the add-on layout the MCP user cannot list "
    "/run/xomtra-secrets (0711), so a readable admin.env does not stop the start",
)
def test_refusal_in_the_addon_layout_as_the_mcp_user(world: Path) -> None:
    master = world / "secrets.env"
    master.write_text(ss.render(ADDON_MASTER))
    master.chmod(0o600)
    secrets = world / "xomtra-secrets"
    ss.addon(master, secrets)
    (secrets / "admin.env").chmod(0o444)  # the mistake R5 is meant to catch
    code = (
        "import sys; from hacore import secretstore as ss; "
        "print(','.join(p.name for p in ss.readable_foreign_files("
        "{ss.ENV_VAR: sys.argv[1]})))"
    )
    run = _as(UID_MCP, sys.executable, "-c", code, str(secrets / "mcp.env"))
    assert run.returncode == 0, run.stderr
    assert _can_read(UID_MCP, secrets / "admin.env")
    assert "admin.env" in run.stdout, run.stdout


@root
def test_mcp_and_admin_read_only_their_own_addon_file(world: Path) -> None:
    master = world / "secrets.env"
    master.write_text(ss.render(ADDON_MASTER))
    master.chmod(0o600)
    secrets = world / "xomtra-secrets"
    ss.addon(master, secrets)
    assert _can_read(UID_MCP, secrets / "mcp.env")
    for other in ("admin.env", "ingest.env"):
        assert not _can_read(UID_MCP, secrets / other), other
    assert not _can_read(UID_MCP, master)
    # The admin GUI is in group xomtra (the worker's): that must not open ingest.env.
    assert _can_read(UID_ADMIN, secrets / "admin.env", groups=(UID_ADMIN, UID_WORKER))
    assert not _can_read(UID_ADMIN, secrets / "ingest.env", groups=(UID_ADMIN, UID_WORKER))
    assert not _can_read(UID_ADMIN, secrets / "mcp.env", groups=(UID_ADMIN, UID_WORKER))


# ---- /data: migration of FastMCP's state and the lake ---------------------------------


@root
def test_upgrade_moves_fastmcp_to_mcp_and_closes_the_worker_home(world: Path) -> None:
    data = _n1_data(world)
    _run_init(world)
    moved = data / "mcp/fastmcp/oauth.json"
    assert moved.is_file()
    assert not (data / "home/fastmcp").exists()
    assert moved.stat().st_uid == UID_MCP
    assert (data / "mcp/fastmcp").stat().st_uid == UID_MCP
    assert _can_read(UID_MCP, moved)
    for home in ("home", "mcp", "admin"):
        assert stat.S_IMODE((data / home).stat().st_mode) == 0o700, home
    assert not _can_read(UID_WORKER, moved)
    assert not _can_create_in(UID_MCP, data / "home")


@root
def test_repeated_init_keeps_the_migrated_state(world: Path) -> None:
    data = _n1_data(world)
    _run_init(world)
    (data / "mcp/fastmcp/oauth.json").write_text('{"kept": true}')
    _run_init(world)
    _run_init(world)
    assert (data / "mcp/fastmcp/oauth.json").read_text() == '{"kept": true}'
    assert not (data / "mcp/fastmcp/fastmcp").exists(), "moved into itself"


@root
def test_old_state_next_to_a_migrated_one_is_left_in_the_worker_home(world: Path) -> None:
    """After a downgrade and a new upgrade both exist: the newer state in /data/mcp wins
    and nothing of the worker's home reaches MCP."""
    data = _n1_data(world)
    _run_init(world)
    (data / "home/fastmcp").mkdir()
    (data / "home/fastmcp/oauth.json").write_text("old")
    _run_init(world)
    assert (data / "mcp/fastmcp/oauth.json").read_text() == "{}"
    assert (data / "home/fastmcp/oauth.json").read_text() == "old"
    assert not _can_read(UID_MCP, data / "home/fastmcp/oauth.json")


@root
def test_fastmcp_as_a_symlink_is_not_moved(world: Path) -> None:
    """A worker of N-1 could leave /data/home/fastmcp pointing at the secrets."""
    data = _n1_data(world)
    shutil.rmtree(data / "home/fastmcp")
    (data / "home/fastmcp").symlink_to(data)
    _run_init(world)
    assert not (data / "mcp/fastmcp").exists()
    assert (data / "secrets.env").stat().st_uid == 0
    assert not _can_read(UID_MCP, data / "secrets.env")


@root
def test_a_symlink_inside_fastmcp_gives_mcp_nothing(world: Path) -> None:
    data = _n1_data(world)
    link = data / "home/fastmcp/key"
    link.symlink_to(data / "secrets.env")
    os.lchown(link, UID_WORKER, UID_WORKER)
    (data / "home/fastmcp/lake").symlink_to(data / "lake")
    _run_init(world)
    secrets = data / "secrets.env"
    assert secrets.stat().st_uid == 0
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600
    assert not _can_read(UID_MCP, data / "mcp/fastmcp/key")
    assert (data / "lake").stat().st_uid == UID_WORKER, "chown followed a link into the lake"
    assert not _can_create_in(UID_MCP, data / "mcp/fastmcp/lake/main/states")


@root
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="finding N171-2 (low): `chown -R -h` changes the inode of a hard link; a hard "
    "link the MCP server of N-1 (uid of the worker) left in its state makes a lake file "
    "MCP's after the upgrade, and with fs.protected_hardlinks=0 MCP of N could link "
    "/data/secrets.env into /data/mcp and get it at the next start",
)
def test_migration_does_not_give_mcp_a_hard_linked_lake_file(world: Path) -> None:
    data = _n1_data(world)
    lake_file = data / "lake/main/states/part-0.parquet"
    # As the MCP server of N-1 (uid 10001) could do with fs.protected_hardlinks=1: it owns
    # both the file and its state directory.
    planted = _as(UID_WORKER, "ln", str(lake_file), str(data / "home/fastmcp/cache"))
    assert planted.returncode == 0, planted.stderr
    _run_init(world)
    assert lake_file.stat().st_uid == UID_WORKER, "the lake file now belongs to MCP"


@root
def test_mcp_reads_but_cannot_write_the_lake_and_admin_can(world: Path) -> None:
    data = _n1_data(world)
    _run_init(world)
    states = data / "lake/main/states"
    for d in (data / "lake", data / "lake/main", states):
        assert stat.S_IMODE(d.stat().st_mode) == 0o2775, d
    assert _can_read(UID_MCP, states / "part-0.parquet")
    for d in (data / "lake", states):
        assert not _can_create_in(UID_MCP, d), d
    rm = _as(UID_MCP, "rm", "-f", str(states / "part-0.parquet"))
    assert rm.returncode != 0
    assert (states / "part-0.parquet").exists()
    # The admin GUI (group xomtra) may wipe the lake (ADR 096).
    assert _can_create_in(UID_ADMIN, states, groups=(UID_ADMIN, UID_WORKER))
    assert (states / "probe").stat().st_gid == UID_WORKER, "setgid lost"


@root
def test_lake_chmod_does_not_follow_a_symlink_out_of_the_lake(world: Path) -> None:
    data = _n1_data(world)
    private = data / "postgres"
    private.mkdir(mode=0o700)
    link = data / "lake/main/pg"
    link.symlink_to(private)
    os.lchown(link, UID_WORKER, UID_WORKER)
    _run_init(world)
    assert stat.S_IMODE(private.stat().st_mode) == 0o700
