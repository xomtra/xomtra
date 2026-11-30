"""Independent negative tests of read only and least privilege (ADR 104 point 3).

Written from the documented behaviour (HLD chapter 2 points 1 and 5, chapter 11;
docs/security.md sections 1 and 8; ADR 098 N2), not from the implementation.

Tests marked ``xfail(strict=True)`` record findings of the review of 2026-11-29
(N1-N3, N8 of the coherence review) that the ADR 107 ("read only
enforced by permissions") would fix. They fail today; once a fix lands they pass, the
strict xfail turns red and the marker must be removed in the same pull request. Each
xfail names the exception of its finding (``raises=``), so a broken harness is red, not
an expected failure.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from hacore import HAClient, HACommandError, secretstore
from hacore.secretstore import CONSUMERS
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

ROOT = Path(__file__).resolve().parents[3]
RUNTIME_SOURCES = [
    ROOT / "packages/hacore/src/hacore",
    ROOT / "services/ingest/src/xomtra_ingest",
    ROOT / "services/mcp-server/src/xomtra_mcp",
]
ADDON = ROOT / "addon/xomtra/rootfs"

# ---- read only towards Home Assistant (HLD 2.1) ---------------------------------------

#: WebSocket commands of Home Assistant that change something (services, scripts,
#: events, users, tokens, configuration).
WRITE_COMMAND = re.compile(
    r"^(call_service|execute_script|fire_event|homeassistant/\w+|"
    r"auth/long_lived_access_token|auth/delete_all_refresh_tokens|"
    r"config/[\w/]*(create|update|delete|remove|change_password)|"
    r"[\w/]+/(create|update|delete|remove|set|reload|restart)|auth/delete_\w+)$"
)
#: The only command that changes something on purpose: xomtra revokes the HA token of
#: the person who just signed in (ADR 084, 098).
DECIDED_EXCEPTIONS = {"auth/delete_refresh_token"}
#: Test helpers that used to ship in the runtime package (ADR 107 point 4 moved them to
#: ``testing/xomtra_testing``).
TEST_HELPERS = {
    ROOT / "packages/hacore/src/hacore/onboarding.py",
    ROOT / "packages/hacore/src/hacore/testing.py",
}


def _write_commands() -> list[str]:
    """String literals naming a write command. A scan of literals only: a command name
    built at run time (f-string, concatenation) is not seen; the client-side allowlist
    of ADR 107 point 1 (test below) is the real guarantee."""
    found = []
    for base in RUNTIME_SOURCES:
        for path in sorted(base.rglob("*.py")):
            name = str(path.relative_to(ROOT))
            for node in ast.walk(ast.parse(path.read_text())):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and WRITE_COMMAND.match(node.value)
                    and node.value not in DECIDED_EXCEPTIONS
                ):
                    found.append(f"{name}:{node.lineno} {node.value}")
    return found


def test_runtime_package_has_no_write_command_of_home_assistant() -> None:
    assert _write_commands() == []


def test_test_helpers_are_not_in_the_runtime_package() -> None:
    package = ROOT / "packages/hacore/src/hacore"
    assert sorted(p.name for p in package.iterdir() if p in TEST_HELPERS) == []


@pytest.mark.parametrize(
    ("command", "payload"),
    [
        ("call_service", {"domain": "lock", "service": "unlock"}),
        ("execute_script", {"sequence": []}),
        ("fire_event", {"event_type": "x"}),
        ("config/auth/create", {"name": "x"}),
        ("auth/long_lived_access_token", {"client_name": "x", "lifespan": 3650}),
        ("config/entity_registry/update", {"entity_id": "lock.door"}),
    ],
)
async def test_client_refuses_write_commands_itself(
    fake_ha: tuple[FakeHA, str], command: str, payload: dict[str, object]
) -> None:
    """Fail-closed in the client: the command never reaches Home Assistant."""
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        with pytest.raises((HACommandError, PermissionError, ValueError)):
            await ha.send_command(command, **payload)
    assert command not in [m["type"] for m in fake.received]


# ---- least privilege of the MCP server (HLD 2.5, ADR 098 N2) --------------------------

#: Secrets the MCP server must never get: HA's token and the key that decrypts it, the
#: superuser of Postgres, the admin GUI's keys and database role.
NOT_FOR_MCP = {
    "XOMTRA_HA_TOKEN",
    "SUPERVISOR_TOKEN",
    "XOMTRA_SETTINGS_KEY",
    "SETTINGS_KEY",
    "POSTGRES_PASSWORD",
    "XOMTRA_ADMIN_SESSION_KEY",
    "ADMIN_SESSION_KEY",
    "AUDIT_ADMIN_PG_PASSWORD",
    "XOMTRA_AUDIT_ADMIN_PASSWORD",
    "OPS_PG_PASSWORD",
    "XOMTRA_OPS_PG_PASSWORD",
}
#: Credentials that can write the lake (owner of the DuckLake catalog, S3 read/write).
LAKE_WRITERS = {"DUCKLAKE_PG_PASSWORD", "S3_ACCESS_KEY", "S3_SECRET_KEY"}


def _consumer(name: str) -> dict[str, str]:
    return dict(next(c for c in CONSUMERS if c.name == name).values)


def test_compose_mcp_gets_no_secret_of_home_assistant_or_the_superuser() -> None:
    mcp = _consumer("mcp")
    assert not (set(mcp) | set(mcp.values())) & NOT_FOR_MCP


def test_compose_mcp_service_gets_no_ha_token_in_its_environment() -> None:
    """Every way compose hands values to the service: environment, env_file, secrets,
    and the secrets volume, where the service may read only its own file."""
    compose = yaml.safe_load((ROOT / "deploy/compose/compose.yaml").read_text())
    mcp = compose["services"]["mcp"]
    env = mcp.get("environment") or {}
    names = set(env) if isinstance(env, dict) else {e.split("=", 1)[0] for e in env}
    assert not names & NOT_FOR_MCP
    assert "env_file" not in mcp
    assert "secrets" not in mcp
    assert dict(env)["XOMTRA_SECRETS_FILE"] == "/secrets/mcp.env"
    # Every mount of /secrets (short or long syntax, volume or bind) is read only, and
    # there is one: the service reads its own file from it.
    mounts = []
    for v in mcp.get("volumes", []):
        if isinstance(v, dict):
            if str(v.get("target", "")).rstrip("/") == "/secrets":
                mounts.append(bool(v.get("read_only")))
        else:
            parts = str(v).split(":")
            if len(parts) > 1 and parts[1].rstrip("/") == "/secrets":
                mounts.append(len(parts) > 2 and "ro" in parts[2].split(","))
    assert mounts
    assert all(mounts)


def test_compose_mcp_cannot_write_the_lake() -> None:
    """Review 2026-11-29 N3, fixed by ADR 107 point 2: the reader role and S3 identity."""
    assert not set(_consumer("mcp").values()) & LAKE_WRITERS
    compose = yaml.safe_load((ROOT / "deploy/compose/compose.yaml").read_text())
    assert compose["services"]["mcp"]["environment"]["XOMTRA_LAKE_PG_USER"] == "ducklake_reader"
    run = (ADDON / "etc/s6-overlay/s6-rc.d/mcp/run").read_text()
    assert "XOMTRA_LAKE_PG_USER=ducklake_reader" in run


def _image_uid(dockerfile: str) -> int:
    users = re.findall(r"^USER\s+(\d+)", (ROOT / dockerfile).read_text(), re.MULTILINE)
    assert users, dockerfile
    return int(users[-1])


def test_compose_mcp_cannot_read_the_secret_files_of_other_services() -> None:
    """The mounted volume holds every service's file (secretstore writes them all into
    one directory); only the owner's uid and mode 0400 keep MCP out of the others
    (ADR 107 point 5: MCP runs as its own uid)."""
    compose = yaml.safe_load((ROOT / "deploy/compose/compose.yaml").read_text())
    user = compose["services"]["mcp"].get("user")
    mcp_uid = (
        int(str(user).split(":")[0])
        if user is not None
        else _image_uid("services/mcp-server/Dockerfile")
    )
    assert mcp_uid != 0
    assert next(c for c in CONSUMERS if c.name == "mcp").uid == mcp_uid
    readable = sorted(
        c.name
        for c in CONSUMERS
        if c.name != "mcp" and c.uid == mcp_uid and set(c.values.values()) & NOT_FOR_MCP
    )
    assert readable == []


def _run_addon_service(service: str, tmp_path: Path) -> dict[str, str]:
    """Run an s6 ``run`` script of the add-on and return what the service process gets:
    its environment and the values of its ``XOMTRA_SECRETS_FILE`` (``s6-setuidgid``
    stubbed; ``__user__`` = the user it runs as).

    Paths of the image (/usr/local/bin, /data, /run) are mapped into ``tmp_path``.
    Without ``S6_KEEP_ENV`` (checked below) s6-overlay starts the run scripts with a
    reset environment and keeps the container's (with ``SUPERVISOR_TOKEN``) in
    ``/run/s6/container_environment``; the harness does the same. The secrets files are
    written by ``hacore.secretstore.addon`` as ``init-xomtra`` does.
    """
    data = tmp_path / "data"
    for home in ("home", "mcp", "admin"):
        (data / home).mkdir(parents=True)
    (data / "secrets.env").write_text(
        "\n".join(
            f"{k}=secret-{k.lower()}"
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
        )
        + "\n"
    )
    run_dir = tmp_path / "run"
    secretstore.addon(data / "secrets.env", run_dir / "xomtra-secrets")
    container = run_dir / "s6/container_environment"
    container.mkdir(parents=True)
    (container / "SUPERVISOR_TOKEN").write_text("supervisor-token")
    (container / "TZ").write_text("Etc/UTC")

    def mapped(text: str) -> str:
        return text.replace("/data/", f"{data}/").replace("/run/", f"{run_dir}/")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    env_script = mapped((ADDON / "usr/local/bin/xomtra-env").read_text())
    # The image's PATH, then the harness's tools (s6-setuidgid stub, sh, python3).
    env_script = env_script.replace("\nPATH=", f"\nPATH={bin_dir}:{os.environ.get('PATH', '')}:")
    (bin_dir / "xomtra-env").write_text(env_script)
    out = tmp_path / f"{service}.env"
    stub = bin_dir / "s6-setuidgid"
    stub.write_text(f'#!/bin/sh\necho "$1" > {out}.user\nenv -0 > {out}\n')
    stub.chmod(0o755)
    run = mapped((ADDON / f"etc/s6-overlay/s6-rc.d/{service}/run").read_text())
    run = run.replace("/usr/local/bin/xomtra-env", str(bin_dir / "xomtra-env"))
    script = tmp_path / f"{service}.run"
    script.write_text(run)
    sh = shutil.which("sh")
    assert sh is not None
    reset_env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    subprocess.run([sh, str(script)], env=reset_env, check=True, timeout=30)  # noqa: S603
    env = dict(item.split("=", 1) for item in out.read_text().split("\0") if "=" in item)
    if secrets_file := env.get("XOMTRA_SECRETS_FILE"):
        env.update(secretstore.parse(Path(secrets_file).read_text()))
    env["__user__"] = (tmp_path / f"{service}.env.user").read_text().strip()
    return env


needs_sh = pytest.mark.skipif(
    shutil.which("sh") is None or shutil.which("python3") is None, reason="needs sh, python3"
)


@needs_sh
def test_addon_environment_harness_sees_what_the_services_get(tmp_path: Path) -> None:
    """The harness itself: the worker reads HA, so it must see the token, and the image
    resets the environment of its services as the harness assumes."""
    dockerfile = (ROOT / "addon/xomtra/Dockerfile").read_text()
    assert not re.search(r"^\s*S6_KEEP_ENV=", dockerfile, re.MULTILINE)
    worker = _run_addon_service("worker", tmp_path)
    assert worker["XOMTRA_HA_TOKEN"] == "supervisor-token"
    assert worker["XOMTRA_LAKE_PG_PASSWORD"] == "secret-ducklake_pg_password"
    assert "SUPERVISOR_TOKEN" not in worker


@needs_sh
def test_addon_mcp_gets_no_token_of_home_assistant_or_the_superuser(tmp_path: Path) -> None:
    mcp = _run_addon_service("mcp", tmp_path)
    leaked = {k for k, v in mcp.items() if k in NOT_FOR_MCP and v}
    values = {v for k, v in mcp.items() if k != "__user__"}
    assert leaked == set()
    assert "supervisor-token" not in values
    # By value: whatever name a secret got, only the MCP server's own may reach it.
    own = {"DUCKLAKE_PG_PASSWORD", "AUDIT_PG_PASSWORD", "XOMTRA_JWT_SIGNING_KEY"}
    secrets = (tmp_path / "data/secrets.env").read_text().splitlines()
    foreign = {line.split("=", 1)[1] for line in secrets if line.split("=", 1)[0] not in own}
    assert "secret-postgres_password" in foreign
    assert values & foreign == set()


@needs_sh
def test_addon_mcp_runs_as_its_own_user(tmp_path: Path) -> None:
    mcp = _run_addon_service("mcp", tmp_path / "mcp")
    others = {s: _run_addon_service(s, tmp_path / s)["__user__"] for s in ("worker", "admin")}
    assert mcp["__user__"] not in others.values()


def test_compose_seaweedfs_binds_its_unauthenticated_servers_to_the_loopback() -> None:
    """Review of #175 P1 (ADR 107 point 2): master, volume server and filer of SeaweedFS
    need no credentials, so from the MCP container they would bypass the read-only S3
    identity. start.sh binds them to the loopback, S3 alone outside it; the upgrade test
    of compose checks the effect from the MCP container."""
    start = (ROOT / "deploy/compose/seaweedfs/start.sh").read_text()
    for flag in (
        "-ip=127.0.0.1",
        "-ip.bind=127.0.0.1",
        "-s3.ip.bind=0.0.0.0",
        "-s3.port.iceberg=0",
        "-s3.port.lance=0",
    ):
        assert re.search(rf"^\s*{re.escape(flag)}\s*\\?$", start, re.MULTILINE), flag
    compose = yaml.safe_load((ROOT / "deploy/compose/compose.yaml").read_text())
    init = compose["services"]["seaweedfs-init"]
    assert init["network_mode"] == "service:seaweedfs"
    assert "seaweedfs:9333" not in (ROOT / "deploy/compose/seaweedfs/create-bucket.sh").read_text()
