"""Secrets volume of the compose edition (ADR 077)."""

import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

from hacore import secretstore as ss


def read(path: Path) -> dict[str, str]:
    return ss.parse(path.read_text())


def test_first_start_generates_everything(tmp_path: Path) -> None:
    master = ss.init(tmp_path, env={}, detected="192.0.2.10")
    assert set(master) == set(ss.KEYS)
    assert all(len(v) == 40 and v.isalnum() for v in master.values())
    assert len(set(master.values())) == len(master)
    assert stat.S_IMODE((tmp_path / "master.env").stat().st_mode) == 0o600
    for name in ("postgres-init", "seaweedfs", "mcp", "admin", "ingest", "caddy"):
        assert stat.S_IMODE((tmp_path / f"{name}.env").stat().st_mode) == 0o400
    mcp = read(tmp_path / "mcp.env")
    # Read only by permissions (ADR 107 point 2): the reader role and S3 identity.
    assert mcp["XOMTRA_LAKE_PG_PASSWORD"] == master["DUCKLAKE_READER_PG_PASSWORD"]
    assert mcp["XOMTRA_S3_ACCESS_KEY"] == master["S3_READ_ACCESS_KEY"]
    assert mcp["XOMTRA_S3_SECRET_KEY"] == master["S3_READ_SECRET_KEY"]
    assert master["DUCKLAKE_READER_PG_PASSWORD"] != master["DUCKLAKE_PG_PASSWORD"]
    assert master["S3_READ_ACCESS_KEY"] != master["S3_ACCESS_KEY"]
    seaweedfs = read(tmp_path / "seaweedfs.env")
    assert seaweedfs["S3_READ_ACCESS_KEY"] == master["S3_READ_ACCESS_KEY"]
    pg_init = read(tmp_path / "postgres-init.env")
    assert pg_init["DUCKLAKE_READER_PASSWORD"] == master["DUCKLAKE_READER_PG_PASSWORD"]
    assert mcp["XOMTRA_AUDIT_PG_PASSWORD"] == master["AUDIT_PG_PASSWORD"]
    assert mcp["XOMTRA_BASE_URL"] == "https://192.0.2.10"
    assert "XOMTRA_AUDIT_ADMIN_PASSWORD" not in mcp  # only what the MCP server needs
    assert "XOMTRA_SETTINGS_KEY" not in mcp  # cannot decrypt the HA token (ADR 098)
    admin = read(tmp_path / "admin.env")
    assert admin["XOMTRA_ADMIN_SESSION_KEY"] == master["XOMTRA_ADMIN_SESSION_KEY"]
    assert admin["XOMTRA_SETTINGS_KEY"] == master["XOMTRA_SETTINGS_KEY"]
    assert "XOMTRA_JWT_SIGNING_KEY" not in admin
    assert read(tmp_path / "caddy.env") == {"XOMTRA_LOCAL_HOST": "192.0.2.10"}
    assert read(tmp_path / "postgres-init.env")["PGPASSWORD"] == master["POSTGRES_PASSWORD"]
    assert (tmp_path / "postgres.password").read_text() == master["POSTGRES_PASSWORD"] + "\n"


def test_later_starts_keep_values_and_add_new_keys(tmp_path: Path) -> None:
    first = ss.init(tmp_path, env={})
    assert ss.init(tmp_path, env={}) == first
    # An older volume without a key of a newer version.
    lines = [f"{k}={v}" for k, v in first.items() if k != "XOMTRA_SETTINGS_KEY"]
    (tmp_path / "master.env").chmod(0o600)
    (tmp_path / "master.env").write_text("\n".join(lines) + "\n")
    later = ss.init(tmp_path, env={})
    assert {k: v for k, v in later.items() if k != "XOMTRA_SETTINGS_KEY"} == {
        k: v for k, v in first.items() if k != "XOMTRA_SETTINGS_KEY"
    }
    assert len(later["XOMTRA_SETTINGS_KEY"]) == 40


def test_existing_env_is_taken_over(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    env = {"POSTGRES_PASSWORD": "old-pg", "S3_SECRET_KEY": "old-s3", "OPS_PG_PASSWORD": "change-me"}
    master = ss.init(tmp_path, env=env)
    assert master["POSTGRES_PASSWORD"] == "old-pg"
    assert master["S3_SECRET_KEY"] == "old-s3"
    assert master["OPS_PG_PASSWORD"] not in {"", "change-me"}
    # The stored value wins over a later, different value in .env.
    again, notes = ss.resolve_master(master, {"POSTGRES_PASSWORD": "other"})
    assert again["POSTGRES_PASSWORD"] == "old-pg"
    assert any("ignored" in n for n in notes)


def test_derived_values_respect_env() -> None:
    assert ss.derived({}, "192.0.2.10") == {
        "XOMTRA_LOCAL_HOST": "192.0.2.10",
        "XOMTRA_BASE_URL": "https://192.0.2.10",
    }
    assert ss.derived({"XOMTRA_LOCAL_HOST": "xomtra.lan"}, "192.0.2.10") == {
        "XOMTRA_BASE_URL": "https://xomtra.lan"
    }
    assert ss.derived({"XOMTRA_BASE_URL": "https://x"}, "192.0.2.10") == {
        "XOMTRA_LOCAL_HOST": "192.0.2.10"
    }
    assert ss.derived({}, "2001:db8::5")["XOMTRA_BASE_URL"] == "https://[2001:db8::5]"
    assert ss.derived(
        {"XOMTRA_ACCESS_MODE": "public", "XOMTRA_PUBLIC_HOST": "m.example.org"}, "x"
    ) == {"XOMTRA_BASE_URL": "https://m.example.org"}
    assert ss.derived({}, None) == {}


def test_load_env(tmp_path: Path) -> None:
    file = tmp_path / "mcp.env"
    file.write_text("# comment\nXOMTRA_A=1\nXOMTRA_B=https://x/y=z\n")
    env = {"XOMTRA_A": "0"}
    assert ss.load_env(env) == []  # not set: nothing happens
    env[ss.ENV_VAR] = str(file)
    assert ss.load_env(env) == ["XOMTRA_A", "XOMTRA_B"]
    assert env["XOMTRA_A"] == "1"
    assert env["XOMTRA_B"] == "https://x/y=z"
    env[ss.ENV_VAR] = str(tmp_path / "missing.env")
    assert ss.load_env(env) == []


def test_render_refuses_line_breaks() -> None:
    with pytest.raises(ValueError, match="line break"):
        ss.render({"A": "x\ny"})


def test_values_with_shell_characters_survive(tmp_path: Path) -> None:
    import subprocess

    odd = 'ci-ops-\'quote $HOME `x` \\ "q" ;&'
    ss.init(tmp_path, env={"OPS_PG_PASSWORD": odd})
    assert ss.parse((tmp_path / "master.env").read_text())["OPS_PG_PASSWORD"] == odd
    file = tmp_path / "ingest.env"
    file.chmod(0o600)
    out = subprocess.run(  # noqa: S603 - fixed test command
        ["sh", "-c", f'set -a; . "{file}"; printf %s "$XOMTRA_OPS_PG_PASSWORD"'],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == odd


# ---- own uid per service (ADR 107 point 5) --------------------------------------------

COMPOSE = Path(__file__).resolve().parents[3] / "deploy/compose/compose.yaml"


def _compose_services() -> dict[str, dict[str, object]]:
    services: dict[str, dict[str, object]] = yaml.safe_load(COMPOSE.read_text())["services"]
    return services


def test_each_file_belongs_to_the_uid_its_service_runs_as() -> None:
    """compose.yaml and the owners in secretstore agree: a service of the xomtra images
    without `user:` runs as their USER (UID_CADDY for caddy, else UID_XOMTRA)."""
    owners = {c.name: c.uid for c in ss.CONSUMERS}
    checked = set()
    for name, service in _compose_services().items():
        env = service.get("environment") or {}
        path = env.get("XOMTRA_SECRETS_FILE") if isinstance(env, dict) else None
        if not path or not str(service.get("image", "")).startswith("${XOMTRA_"):
            continue
        consumer = Path(str(path)).stem
        image_uid = ss.UID_CADDY if "CADDY" in str(service["image"]) else ss.UID_XOMTRA
        uid = int(str(service.get("user", image_uid)).split(":")[0])
        assert owners[consumer] == uid, name
        checked.add(name)
    assert {"mcp", "admin", "ingest-stream", "caddy"} <= checked


def test_services_facing_clients_have_their_own_uid() -> None:
    uids = {c.name: c.uid for c in ss.CONSUMERS}
    assert len({uids["mcp"], uids["admin"], uids["ingest"], ss.UID_CADDY}) == 4


class _FakeOwners:
    """Owners by inode, as if every file belonged to 10001 until chowned."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.owner: dict[tuple[int, int], tuple[int, int]] = {}
        self.calls: list[str] = []
        monkeypatch.setattr(ss.os, "geteuid", lambda: 0)
        monkeypatch.setattr(ss, "_ids", self.ids)
        monkeypatch.setattr(ss.os, "chown", self.chown)

    def _key(self, name: str | Path, dir_fd: int | None) -> tuple[int, int]:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return st.st_dev, st.st_ino

    def ids(self, name: str | Path, dir_fd: int | None = None) -> tuple[int, int]:
        return self.owner.get(self._key(name, dir_fd), (ss.UID_XOMTRA, ss.UID_XOMTRA))

    def chown(
        self,
        name: str | Path,
        uid: int,
        gid: int,
        *,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        assert follow_symlinks is False
        self.owner[self._key(name, dir_fd)] = (uid, gid)
        self.calls.append(str(name))


def test_own_volumes_gives_an_old_volume_to_the_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    volume = tmp_path / "mcp-data"
    (volume / "fastmcp" / "x").mkdir(parents=True)
    (volume / "fastmcp" / "x" / "clients.json").write_text("{}")
    owners = _FakeOwners(monkeypatch)
    missing = tmp_path / "not-mounted"
    changed = ss.own_volumes({volume: ss.UID_MCP, missing: ss.UID_MCP})
    assert sorted(changed) == sorted([volume, *volume.rglob("*")])
    assert set(owners.owner.values()) == {(ss.UID_MCP, ss.UID_MCP)}
    # A later start changes nothing.
    owners.calls.clear()
    assert ss.own_volumes({volume: ss.UID_MCP}) == []
    assert owners.calls == []


def test_own_volumes_does_not_follow_a_symlink_out_of_the_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "secrets"
    outside.mkdir()
    (outside / "master.env").write_text("x")
    volume = tmp_path / "mcp-data"
    volume.mkdir()
    (volume / "link").symlink_to(outside)
    (volume / "file-link").symlink_to(outside / "master.env")
    owners = _FakeOwners(monkeypatch)
    changed = ss.own_volumes({volume: ss.UID_MCP})
    assert sorted(changed) == [volume, volume / "file-link", volume / "link"]
    assert owners.ids(outside) == (ss.UID_XOMTRA, ss.UID_XOMTRA)
    assert owners.ids(outside / "master.env") == (ss.UID_XOMTRA, ss.UID_XOMTRA)
    # A symlinked volume root is not walked at all.
    assert ss.own_volumes({volume / "link": ss.UID_MCP}) == []


def test_own_volumes_skips_a_path_that_disappears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    volume = tmp_path / "mcp-data"
    volume.mkdir()
    (volume / "spill.tmp").write_text("x")
    (volume / "keep").write_text("x")
    owners = _FakeOwners(monkeypatch)

    def ids(name: str | Path, dir_fd: int | None = None) -> tuple[int, int]:
        if str(name) == "spill.tmp":
            raise FileNotFoundError(name)
        return owners.ids(name, dir_fd)

    monkeypatch.setattr(ss, "_ids", ids)
    assert sorted(ss.own_volumes({volume: ss.UID_MCP})) == [volume, volume / "keep"]


def test_own_volumes_fails_when_a_directory_cannot_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    volume = tmp_path / "mcp-data"
    (volume / "locked").mkdir(parents=True)
    _FakeOwners(monkeypatch)
    real_scandir = os.scandir

    def scandir(path: object) -> object:
        if isinstance(path, int) and os.readlink(f"/proc/self/fd/{path}").endswith("locked"):
            raise PermissionError(path)
        return real_scandir(path)  # type: ignore[call-overload]

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(PermissionError):
        ss.own_volumes({volume: ss.UID_MCP})


def test_own_volumes_does_nothing_without_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ss.os, "geteuid", lambda: 1000)
    assert ss.own_volumes({tmp_path: ss.UID_MCP}) == []


def test_init_writes_each_file_with_the_owner_and_mode_of_its_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write path, not only the model: chown as root is captured."""
    owners: dict[str, int] = {}
    monkeypatch.setattr(ss.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        ss.os, "chown", lambda path, uid, gid: owners.__setitem__(Path(path).name, uid)
    )
    ss.init(tmp_path, env={})
    files = {f".{c.name}.env.tmp": c.uid for c in ss.CONSUMERS}
    assert {k: v for k, v in owners.items() if k in files} == files
    assert owners[".mcp.env.tmp"] == ss.UID_MCP
    assert owners[".admin.env.tmp"] == ss.UID_ADMIN
    assert owners[".ingest.env.tmp"] == ss.UID_XOMTRA
    for c in ss.CONSUMERS:
        assert stat.S_IMODE((tmp_path / f"{c.name}.env").stat().st_mode) == 0o400


# ---- Home Assistant add-on (ADR 107 point 3) ------------------------------------------

ROOT = Path(__file__).resolve().parents[3]
ADDON = ROOT / "addon/xomtra"
ADDON_MASTER = {
    "POSTGRES_PASSWORD": "pg",
    "DUCKLAKE_PG_PASSWORD": "lake",
    "DUCKLAKE_READER_PG_PASSWORD": "lake-reader",
    "OPS_PG_PASSWORD": "ops",
    "AUDIT_PG_PASSWORD": "audit",
    "AUDIT_ADMIN_PG_PASSWORD": "audit-admin",
    "XOMTRA_JWT_SIGNING_KEY": "jwt",
    "XOMTRA_ADMIN_SESSION_KEY": "session",
}


def test_addon_writes_one_file_per_service_with_only_its_values(tmp_path: Path) -> None:
    (tmp_path / "secrets.env").write_text(ss.render(ADDON_MASTER))
    ss.addon(tmp_path / "secrets.env", tmp_path / "run")
    assert sorted(p.name for p in (tmp_path / "run").iterdir()) == [
        "admin.env",
        "ingest.env",
        "mcp.env",
    ]
    assert stat.S_IMODE((tmp_path / "run").stat().st_mode) == 0o711
    # The MCP server reads the catalog as ducklake_reader (ADR 107 point 2).
    assert read(tmp_path / "run/mcp.env") == {
        "XOMTRA_LAKE_PG_PASSWORD": "lake-reader",
        "XOMTRA_AUDIT_PG_PASSWORD": "audit",
        "XOMTRA_JWT_SIGNING_KEY": "jwt",
    }
    assert read(tmp_path / "run/admin.env") == {
        "XOMTRA_LAKE_PG_PASSWORD": "lake",
        "XOMTRA_AUDIT_ADMIN_PASSWORD": "audit-admin",
        "XOMTRA_ADMIN_SESSION_KEY": "session",
    }
    assert read(tmp_path / "run/ingest.env") == {
        "XOMTRA_LAKE_PG_PASSWORD": "lake",
        "XOMTRA_OPS_PG_PASSWORD": "ops",
    }
    for name in ss.ADDON_CONSUMERS:
        assert stat.S_IMODE((tmp_path / f"run/{name}.env").stat().st_mode) == 0o400


@pytest.mark.skipif(os.geteuid() != 0, reason="chown needs root")
def test_addon_files_belong_to_the_users_of_the_addon(tmp_path: Path) -> None:
    (tmp_path / "secrets.env").write_text(ss.render(ADDON_MASTER))
    ss.addon(tmp_path / "secrets.env", tmp_path / "run")
    owners = {p.stem: p.stat().st_uid for p in (tmp_path / "run").iterdir()}
    # The admin GUI runs as the worker in the add-on (it may wipe the lake, ADR 096).
    assert owners == {"ingest": ss.UID_XOMTRA, "mcp": ss.UID_MCP, "admin": ss.UID_XOMTRA}


def _addon_users() -> dict[str, int]:
    text = (ADDON / "Dockerfile").read_text()
    return {name: int(uid) for uid, name in re.findall(r"--uid (\d+) .*?(xomtra[-\w]*)\s", text)}


def test_addon_services_run_as_the_owner_of_their_secrets_file() -> None:
    """Each s6 service runs as the user that owns the file it reads, the MCP server with
    the uid of compose, so it reads no other service's secrets."""
    users = _addon_users()
    assert users == {"xomtra": 10001, "xomtra-mcp": 10003}
    uids = ss.ADDON_OWNERS
    assert uids["mcp"] == next(c.uid for c in ss.CONSUMERS if c.name == "mcp")
    for service, consumer in (("worker", "ingest"), ("mcp", "mcp"), ("admin", "admin")):
        run = (ADDON / f"rootfs/etc/s6-overlay/s6-rc.d/{service}/run").read_text()
        assert f"XOMTRA_SECRETS_FILE=/run/xomtra-secrets/{consumer}.env" in run
        user = re.search(r"^exec s6-setuidgid (\S+) ", run, re.MULTILINE)
        assert user, service
        assert users[user.group(1)] == uids[consumer], service
        assert ("SUPERVISOR_TOKEN" in run) == (service != "mcp"), service


def test_addon_image_does_not_keep_the_container_environment() -> None:
    text = (ADDON / "Dockerfile").read_text()
    assert not re.search(r"^\s*S6_KEEP_ENV=", text, re.MULTILINE)
    env = (ADDON / "rootfs/usr/local/bin/xomtra-env").read_text()
    assert "secrets.env" not in env  # the common environment holds no secrets
    init = (ADDON / "rootfs/etc/s6-overlay/scripts/init-xomtra").read_text()
    assert "chmod 0700 /run/s6/container_environment" in init


def test_readable_foreign_files_names_what_is_not_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("mcp.env", "admin.env", "ingest.env", "master.env"):
        (tmp_path / name).write_text("X=1\n")
    (tmp_path / "link.env").symlink_to(tmp_path / "admin.env")
    readable = {"mcp.env", "ingest.env", "link.env"}
    monkeypatch.setattr(ss.os, "access", lambda p, mode: Path(p).name in readable)
    env = {ss.ENV_VAR: str(tmp_path / "mcp.env")}
    # A link counts by its target; master.env is a known name.
    assert [p.name for p in ss.readable_foreign_files(env)] == ["ingest.env", "link.env"]
    assert ss.readable_foreign_files({}) == []
    assert ss.readable_foreign_files({ss.ENV_VAR: str(tmp_path / "missing/x.env")}) == []


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root to switch to another uid")
def test_readable_foreign_files_as_the_mcp_user_in_the_addon_directory() -> None:
    """The real case: the add-on's files, checked by a process of the MCP user."""
    # pytest's own temporary directories are root's only: one the MCP user can reach.
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        tmp_path.chmod(0o755)
        _check_as_mcp_user(tmp_path)


def _check_as_mcp_user(tmp_path: Path) -> None:
    (tmp_path / "secrets.env").write_text(ss.render(ADDON_MASTER))
    ss.addon(tmp_path / "secrets.env", tmp_path / "run")
    code = (
        "import os, sys; from hacore import secretstore as ss; "
        "os.setgid(ss.UID_MCP); os.setuid(ss.UID_MCP); "
        "print(sorted(p.name for p in ss.readable_foreign_files({ss.ENV_VAR: sys.argv[1]})))"
    )

    def check(path: Path) -> str:
        out = subprocess.run(  # noqa: S603
            [sys.executable, "-c", code, str(path)], capture_output=True, text=True, check=True
        )
        return out.stdout.strip()

    # The directory is 0711: MCP cannot list it, the known names are checked anyway.
    assert check(tmp_path / "run/mcp.env") == "[]"
    (tmp_path / "run/admin.env").chmod(0o444)  # a wrong mode is caught
    assert check(tmp_path / "run/mcp.env") == "['admin.env']"
