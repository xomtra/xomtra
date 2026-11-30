"""Secrets volume of the compose edition (ADR 077)."""

import os
import stat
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
    assert mcp["XOMTRA_LAKE_PG_PASSWORD"] == master["DUCKLAKE_PG_PASSWORD"]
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
