"""The copy-paste blocks of the Docker Compose guides run as pasted (no values to fill in)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DOCS = [
    REPO / "docs/setup" / n
    for n in (
        "docker.md",
        "backup.md",
        "uninstall.md",
        "troubleshooting.md",
        "entra-app-registration.md",
        "claude-connector.md",
        "switch-sign-in.md",
    )
]
FIND = "--format '{{.Label \"com.docker.compose.project.working_dir\"}}'"


def _blocks() -> list[tuple[str, str]]:
    found = []
    for path in DOCS:
        text = path.read_text(encoding="utf-8")
        for block in re.findall(r"```bash\n(.*?)```", text, re.DOTALL):
            if block.startswith("(\n"):
                found.append((path.name, block))
    return found


BLOCKS = _blocks()


def test_guides_have_the_blocks() -> None:
    # install, address, upgrade, cold backup (x3), hot backup, restore of each, stop, delete,
    # diagnostics, log, switch to Entra and back to Home Assistant,
    # Cloudflare token, Claude's IP ranges
    assert len(BLOCKS) == 17


@pytest.mark.parametrize(("name", "block"), BLOCKS)
def test_block_is_a_strict_subshell(name: str, block: str) -> None:
    lines = block.splitlines()
    assert lines[0] == "(", name
    assert lines[-1] == ")", name
    assert lines[1] == "set -eu", name
    for shell in ("bash", "sh"):
        path = shutil.which(shell)
        if path:
            # The block is only parsed (-n), never run; it comes from this repository.
            subprocess.run([path, "-n"], input=block, text=True, check=True)  # noqa: S603


@pytest.mark.parametrize(("name", "block"), BLOCKS)
def test_block_finds_the_installation_or_creates_it(name: str, block: str) -> None:
    if "tar -xzf" in block and '-C "$HOME"' in block:
        assert 'cd "$HOME/xomtra/deploy/compose"' in block  # the install
    elif "docker compose create" in block:  # a restore: there is no installation to find
        assert 'D="$HOME/xomtra/deploy/compose"' in block, name
    else:
        assert FIND in block, name
        assert 'case "$D" in */xomtra/deploy/compose)' in block, name


def test_version_is_set_in_every_block_that_downloads() -> None:
    for name, block in BLOCKS:
        if "$VERSION" in block:
            assigned = re.search(r"^VERSION=\S", block, re.MULTILINE)
            assert assigned, name
            assert assigned.start() < block.index("$VERSION"), name


def test_delete_asks_first() -> None:
    deletes = [b for _, b in BLOCKS if "down -v" in b]
    assert deletes
    for block in deletes:
        assert block.index("read -r answer < /dev/tty") < block.index("down -v")
        assert '[ "$answer" = DELETE ]' in block


def test_backup_block_is_the_same_everywhere() -> None:
    making = [b for _, b in BLOCKS if "xomtra-backup/$(date" in b]
    hot = [b for b in making if "pg_dumpall" in b]
    assert len(hot) == 1
    assert len(making) == 4
    assert len(set(making) - set(hot)) == 1


def test_a_backup_is_private_before_anything_is_written() -> None:
    for name, block in BLOCKS:
        if "xomtra-backup/$(date" in block:
            private = block.index('chmod 700 "$HOME/xomtra-backup" "$B"')
            assert private < block.index("tar czf"), name
            assert 'sh -v "xomtra_$v"' in block, name
            assert "umask 077 && tar czf" in block, name
        if "pg_dumpall" in block:
            assert block.index("umask 077\n") < block.index("mkdir -p") < block.index("pg_dumpall")


def test_backup_and_restore_download_no_helper_image() -> None:
    # A pull of a helper image hung on a host without DNS while the stack was stopped:
    # the archives are packed with the stack's own Postgres image, without network.
    for path in DOCS:
        for block in re.findall(r"```bash\n(.*?)```", path.read_text(encoding="utf-8"), re.DOTALL):
            assert "alpine" not in block, path.name
            for run in re.findall(r"docker run --rm [^\n]*", block):
                if "xomtra_$v" in run:
                    assert "--network none" in run, path.name
                    assert run.rstrip(" \\").endswith('"$I"'), path.name
            if '"$I"' in block:
                # the image is found before it is used, after the containers exist,
                # and before anything is stopped or copied
                found = block.index("I=$(docker inspect --format '{{.Image}}' \"$")
                assert found < block.index('"$I"'), path.name
                if "docker compose create" in block:
                    assert block.index("docker compose create") < found, path.name
                for step in ("docker compose stop", "lake_rclone sync", "mkdir -p"):
                    if step in block:
                        assert found < block.index(step), (path.name, step)


# --- The blocks run against stub `curl` and `docker` (no network, no Docker) -----------

CURL = r"""#!/bin/sh
# Serves the fake release in $REL; -w url_effective answers the redirect of "latest".
out=""; url=""; w=""
while [ $# -gt 0 ]; do
  case "$1" in -o) out="$2"; shift ;; -w) w="$2"; shift ;; -*) ;; *) url="$1" ;; esac
  shift
done
if [ -n "$w" ]; then echo "https://github.com/xomtra/xomtra/releases/tag/v$LATEST"; exit 0; fi
cp "$REL/$(basename "$url")" "$out"
"""

DOCKER = r"""#!/bin/sh
# Installed when $STATE/dir names the stack directory; "compose ps" reports the pins in .env.
echo "docker $*" >> "$STATE/log"
case "$1 $2" in
  "ps -aq") [ -f "$STATE/dir" ] && echo 0123456789ab; exit 0 ;;
  "ps -a"|"ps --filter") [ -f "$STATE/dir" ] && cat "$STATE/dir"; exit 0 ;;
  "volume ls") [ -f "$STATE/volumes" ] && echo xomtra_secrets; exit 0 ;;
  "run --rm") [ -f "$STATE/fail_run" ] && exit 1; exit 0 ;;
esac
if [ "$*" = "compose ps -aq postgres" ]; then
  [ -f "$STATE/no_postgres" ] || echo 0123456789ab; exit 0
fi
[ "$1" = inspect ] && echo sha256:stack-postgres-image && exit 0
if [ "$1 $2" = "compose logs" ]; then
  cat "$STATE/logs"; [ -f "$STATE/fail_logs" ] && exit 1; exit 0
fi
if [ "$*" = "compose exec -T admin xomtra-admin diagnostics" ]; then
  [ -f "$STATE/fail_exec" ] && exit 1
  echo '{"format": 1}'; exit 0
fi
if [ "$1 $2" = "compose ps" ]; then
  case "$*" in
    *ExitCode*) [ -f "$STATE/crash" ] && echo "mcp restarting 1"
                [ -f "$STATE/paused" ] && echo "admin paused 0"
                echo "mcp running 0"; echo "migrate exited 0" ;;
    *) [ -f "$STATE/stale" ] && echo "mcp ghcr.io/xomtra/xomtra-mcp:0.0.1" && exit 0
       sed -n 's/^XOMTRA_\([A-Z]*\)_IMAGE=/svc /p' .env ;;
  esac
fi
exit 0
"""


def _release(root: Path, version: str) -> Path:
    rel = root / f"rel-{version}"
    stack = rel / "src/xomtra/deploy/compose"
    stack.mkdir(parents=True)
    (stack / "compose.yaml").write_text(f"name: xomtra # {version}\n")
    tar = f"xomtra-{version}-compose.tar.gz"
    subprocess.run(["tar", "-czf", str(rel / tar), "-C", str(rel / "src"), "xomtra"], check=True)  # noqa: S603, S607
    images = f"xomtra-{version}-images.env"
    (rel / images).write_text(
        "".join(
            f"XOMTRA_{n}_IMAGE=ghcr.io/xomtra/xomtra-{n.lower()}:{version}@sha256:{'a' * 64}\n"
            for n in ("MCP", "INGEST", "CADDY")
        )
    )
    sha256sum = shutil.which("sha256sum") or "sha256sum"
    sums = subprocess.run(  # noqa: S603
        [sha256sum, tar, images], cwd=rel, capture_output=True, text=True, check=True
    ).stdout
    (rel / "SHA256SUMS").write_text(sums + f"{'b' * 64}  other-asset.tar.gz\n")
    return rel


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    if not shutil.which("sha256sum") or not shutil.which("bash"):
        pytest.skip("needs coreutils and bash")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, text in (("curl", CURL), ("docker", DOCKER)):
        (stubs / name).write_text(text)
        (stubs / name).chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    return {
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "HOME": str(home),
        "STATE": str(state),
        "TMPDIR": str(tmp_path),
        "ROOT": str(tmp_path),
    }


def _block(name: str, marker: str) -> str:
    text = (REPO / "docs/setup" / name).read_text(encoding="utf-8")
    return next(b for b in re.findall(r"```bash\n(.*?)```", text, re.DOTALL) if marker in b)


def _run(block: str, env: dict[str, str], version: str) -> subprocess.CompletedProcess[str]:
    root = Path(env["ROOT"])
    rel = root / f"rel-{version}"
    if not rel.exists():
        _release(root, version)
    run_env = {**env, "REL": str(rel), "LATEST": version}
    block = re.sub(r"^VERSION=[0-9.]+$", f"VERSION={version}", block, flags=re.MULTILINE)
    return subprocess.run(  # noqa: S603
        [shutil.which("bash") or "bash"],
        input=block,
        text=True,
        capture_output=True,
        env=run_env,
        check=False,
    )


INSTALL = ("docker.md", '-C "$HOME"')
UPGRADE = ("docker.md", "Upgrading xomtra")
BACKUP = ("backup.md", "xomtra-backup/")


def _install(env: dict[str, str]) -> Path:
    result = _run(_block(*INSTALL), env, "1.0.0")
    assert result.returncode == 0, result.stderr
    stack = Path(env["HOME"]) / "xomtra/deploy/compose"
    (Path(env["STATE"]) / "dir").write_text(f"{stack}\n")
    return stack


def test_install_pins_images_and_keeps_env_private(env: dict[str, str]) -> None:
    stack = _install(env)
    dotenv = stack / ".env"
    assert ":1.0.0@sha256:" in dotenv.read_text()
    assert dotenv.stat().st_mode & 0o777 == 0o600
    assert "compose up -d" in (Path(env["STATE"]) / "log").read_text()


def test_install_refuses_an_existing_installation(env: dict[str, str]) -> None:
    _install(env)
    result = _run(_block(*INSTALL), env, "1.0.0")
    assert result.returncode != 0
    assert "already installed" in result.stderr


def test_install_refuses_a_file_missing_from_sha256sums(env: dict[str, str]) -> None:
    rel = _release(Path(env["ROOT"]), "1.0.0")
    sums = (rel / "SHA256SUMS").read_text().splitlines()
    (rel / "SHA256SUMS").write_text("\n".join(x for x in sums if "images.env" not in x) + "\n")
    result = _run(_block(*INSTALL), env, "1.0.0")
    assert result.returncode != 0
    assert not (Path(env["HOME"]) / "xomtra").exists()


def test_upgrade_replaces_pins_and_keeps_settings(env: dict[str, str]) -> None:
    stack = _install(env)
    with (stack / ".env").open("a") as f:
        f.write("XOMTRA_LOCAL_HOST=xomtra.home.arpa\n")
    result = _run(_block(*UPGRADE), env, "1.1.0")
    assert result.returncode == 0, result.stderr
    assert "OK: xomtra 1.1.0 runs in" in result.stdout
    text = (stack / ".env").read_text()
    assert ":1.1.0@sha256:" in text
    assert ":1.0.0@" not in text
    assert "XOMTRA_LOCAL_HOST=xomtra.home.arpa" in text
    assert "# 1.1.0" in (stack / "compose.yaml").read_text()
    assert list(stack.glob(".env.bak-*"))


def test_upgrade_refuses_a_tampered_archive(env: dict[str, str]) -> None:
    stack = _install(env)
    rel = _release(Path(env["ROOT"]), "1.1.0")
    with (rel / "xomtra-1.1.0-compose.tar.gz").open("ab") as f:
        f.write(b"x")
    result = _run(_block(*UPGRADE), env, "1.1.0")
    assert result.returncode != 0
    assert "# 1.0.0" in (stack / "compose.yaml").read_text()
    assert ":1.0.0@" in (stack / ".env").read_text()


@pytest.mark.parametrize(
    ("flag", "message"),
    [("stale", "old image"), ("crash", "not running"), ("paused", "not running")],
)
def test_upgrade_reports_an_error(env: dict[str, str], flag: str, message: str) -> None:
    _install(env)
    (Path(env["STATE"]) / flag).touch()
    result = _run(_block(*UPGRADE), env, "1.1.0")
    assert result.returncode != 0
    assert message in result.stderr
    assert "OK:" not in result.stdout


def test_upgrade_without_installation(env: dict[str, str]) -> None:
    result = _run(_block(*UPGRADE), env, "1.1.0")
    assert result.returncode != 0
    assert "No xomtra installation found" in result.stderr


def test_backup_packs_with_the_stack_image(env: dict[str, str]) -> None:
    _install(env)
    log = Path(env["STATE"]) / "log"
    log.write_text("")
    result = _run(_block(*BACKUP), env, "1.0.0")
    assert result.returncode == 0, result.stderr
    runs = [c for c in log.read_text().splitlines() if c.startswith("docker run")]
    assert len(runs) == 4
    assert all("--network none" in c and "sha256:stack-postgres-image" in c for c in runs)


def test_backup_without_postgres_container_stops_nothing(env: dict[str, str]) -> None:
    _install(env)
    (Path(env["STATE"]) / "no_postgres").touch()
    log = Path(env["STATE"]) / "log"
    log.write_text("")
    result = _run(_block(*BACKUP), env, "1.0.0")
    assert result.returncode != 0
    assert "No postgres container" in result.stderr
    assert "docker compose stop" not in log.read_text()
    assert not (Path(env["HOME"]) / "xomtra-backup").exists()


def test_failed_backup_starts_the_stack_again(env: dict[str, str]) -> None:
    _install(env)
    (Path(env["STATE"]) / "fail_run").touch()
    log = Path(env["STATE"]) / "log"
    log.write_text("")
    result = _run(_block(*BACKUP), env, "1.0.0")
    assert result.returncode != 0
    calls = log.read_text().splitlines()
    assert calls.index("docker compose stop") < calls.index("docker compose up -d")


def test_delete_refuses_a_directory_that_is_not_an_installation(env: dict[str, str]) -> None:
    stack = _install(env)
    (stack / "compose.yaml").unlink()
    block = _block("uninstall.md", "down -v").replace("read -r answer < /dev/tty", "answer=DELETE")
    result = _run(block, env, "1.0.0")
    assert result.returncode != 0
    assert (Path(env["HOME"]) / "xomtra").exists()
    assert "down -v" not in (Path(env["STATE"]) / "log").read_text()


def test_delete_removes_the_installation_after_delete(env: dict[str, str]) -> None:
    _install(env)
    block = _block("uninstall.md", "down -v").replace("read -r answer < /dev/tty", "answer=DELETE")
    result = _run(block, env, "1.0.0")
    assert result.returncode == 0, result.stderr
    assert not (Path(env["HOME"]) / "xomtra").exists()
    assert Path(env["HOME"]).exists()


def test_delete_without_delete_changes_nothing(env: dict[str, str]) -> None:
    _install(env)
    block = _block("uninstall.md", "down -v").replace("read -r answer < /dev/tty", "answer=yes")
    result = _run(block, env, "1.0.0")
    assert result.returncode != 0
    assert (Path(env["HOME"]) / "xomtra/deploy/compose/.env").exists()
    assert "down -v" not in (Path(env["STATE"]) / "log").read_text()


def test_install_refuses_volumes_of_an_earlier_installation(env: dict[str, str]) -> None:
    (Path(env["STATE"]) / "volumes").touch()
    result = _run(_block(*INSTALL), env, "1.0.0")
    assert result.returncode != 0
    assert "earlier xomtra" in result.stderr
    assert not (Path(env["HOME"]) / "xomtra").exists()


def test_upgrade_never_goes_back(env: dict[str, str]) -> None:
    stack = _install(env)
    result = _run(_block(*UPGRADE), env, "0.9.0")
    assert result.returncode != 0
    assert "newer" in result.stderr
    assert ":1.0.0@" in (stack / ".env").read_text()
    assert "# 1.0.0" in (stack / "compose.yaml").read_text()


def test_upgrade_finishes_an_unfinished_install(env: dict[str, str]) -> None:
    _install(env)  # containers exist (state dir), the first start may have failed
    result = _run(_block(*UPGRADE), env, "1.0.0")
    assert result.returncode == 0, result.stderr
    assert "OK: xomtra 1.0.0 runs in" in result.stdout


# --- Troubleshooting: the log block redacts before anything is saved (ADR 114) ---------

LOGS = ("troubleshooting.md", "xomtra-logs-")
DIAGNOSTICS = ("troubleshooting.md", "xomtra-admin diagnostics")
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJuZWcxIn0.c2lnbmF0dXJlLXBsYW50ZWQ"
SAMPLE = f"""\
ingest-1  | 2026-11-30T21:00:00Z 2026-11-30 21:00:00,000 INFO x: Connecting to http://192.0.2.10:8123/api/websocket
ingest-1  | 2026-11-30T21:00:01Z 2026-11-30 21:00:01,000 DEBUG x: Authorization: Bearer {JWT}
mcp-1  | 2026-11-30T21:00:02Z 2026-11-30 21:00:02,000 INFO xomtra.audit: {{"ts": "2026-11-30T21:00:02Z", "username": "jana", "tool": "query_sql", "decision": "allowed"}}
mcp-1  | 2026-11-30T21:00:02Z 2026-11-30 21:00:02,001 INFO xomtra.audit: {{"username":"jana","decision":"denied"}}
mcp-1  | 2026-11-30T21:00:03Z 2026-11-30 21:00:03,000 WARNING x: token xmt_0123456789ab_SecretPart-123 refused
admin-1  | 2026-11-30T21:00:04Z 2026-11-30 21:00:04,000 INFO x: password=hunter2planted mail jana.novak@example.org
admin-1  | 2026-11-30T21:00:04Z 2026-11-30 21:00:04,001 INFO x: Authorization: Basic dXNlcjpwbGFudGVk
w-1 | 2026-11-30T21:00:05Z x: person.jana_novak at sensor.bedroom_temp, again person.jana_novak
worker-1  | 2026-11-30T21:00:06Z INFO x: binary_sensor.front_door from fe80::1:2:3:4 and https://ha.example.org/path
worker-1  | 2026-11-30T21:00:06Z INFO x: HTTPS://HA.EXAMPLE.NET/api, wss://ha.example.com:8123/ws, [2001:db8::7]:8123, ::1
worker-1  | 2026-11-30T21:00:07Z 2026-11-30 21:00:07,000 INFO xomtra_mcp.admin.app: started in 0.5 s
worker-1  | 2026-11-30T21:00:08Z INFO xomtra_mcp.lock.store: held,sensor.attic_temp
worker-1  | 2026-11-30T21:00:09Z INFO x: sun.sun, group.family_phones, image_processing.porch_cam
admin-1  | 2026-11-30T21:00:10Z INFO x: token=plantedtok1 secret: plantedsec2 api_key="plantedkey3"
admin-1  | 2026-11-30T21:00:11Z INFO x: {{"password": "plantedpw4", "SECRET_KEY": 'plantedsk5', "n": 1}}
"""  # noqa: E501 (real log lines)
PLANTED = (
    "192.0.2.10",
    JWT,
    "jana",
    "xmt_0123456789ab",
    "SecretPart",
    "hunter2planted",
    "dXNlcjpwbGFudGVk",
    "example.org",
    "EXAMPLE.NET",
    "example.com",
    "2001:db8",
    "::1",
    "bedroom",
    "front_door",
    "attic",
    "family_phones",
    "porch_cam",
    "plantedtok1",
    "plantedsec2",
    "plantedkey3",
    "plantedpw4",
    "plantedsk5",
    "fe80::1",
)


def _installed(env: dict[str, str]) -> None:
    stack = Path(env["ROOT"]) / "srv/xomtra/deploy/compose"
    stack.mkdir(parents=True)
    (Path(env["STATE"]) / "dir").write_text(f"{stack}\n")


def test_log_block_redacts_and_numbers_entities(env: dict[str, str]) -> None:
    _installed(env)
    (Path(env["STATE"]) / "logs").write_text(SAMPLE)
    result = _run(_block(*LOGS), env, "1.0.0")
    assert result.returncode == 0, result.stderr
    (saved,) = Path(env["HOME"]).glob("xomtra-logs-*.txt")
    assert saved.stat().st_mode & 0o777 == 0o600
    text = saved.read_text()
    for planted in PLANTED:
        assert planted not in text, planted
    assert '"decision"' not in text  # audit lines left out, whatever their spacing
    assert "xomtra.audit" not in text
    assert "person.e1 at sensor.e2, again person.e1" in text  # same entity, same number
    assert "binary_sensor.e3" in text
    assert "http://<host>/api/websocket" in text
    assert "Bearer <token>" in text
    assert "xomtra_mcp.admin.app: started in 0.5 s" in text  # module names stay
    assert "2026-11-30T21:00:07Z 2026-11-30 21:00:07,000" in text  # timestamps stay
    assert "xomtra_mcp.lock.store: held,sensor.e4" in text  # whole entity IDs only
    assert "Basic <token>" in text
    assert "sun.e5, group.e6, image_processing.e7" in text
    assert 'token=<redacted> secret: <redacted> api_key="<redacted>"' in text  # names stay
    assert '{"password": "<redacted>", "SECRET_KEY": \'<redacted>\', "n": 1}' in text
    assert "HTTPS://<host>/api, wss://<host>/ws, [<ip6>]:8123, <ip6>" in text
    assert "docker compose logs --since 24h" in (Path(env["STATE"]) / "log").read_text()


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
SERVICES = (
    "mcp-server/src/xomtra_mcp",
    "mcp-server/src/xomtra_mcp/admin",
    "ingest/src/xomtra_ingest",
)


def test_services_log_in_the_format_the_block_expects() -> None:
    for service in SERVICES:
        main = (REPO / "services" / service / "__main__.py").read_text(encoding="utf-8")
        assert f'format="{LOG_FORMAT}"' in main, service


def _real_audit_lines() -> str:
    """Audit records as the product logs them: its sink, logger and log format."""
    import asyncio
    import io
    import logging

    from xomtra_mcp import audit

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    audit.logger.addHandler(handler)
    level = audit.logger.level
    audit.logger.setLevel(logging.INFO)
    try:
        for decision, outcome in (("allowed", "ok"), ("denied", "denied")):
            record = audit.AuditRecord(
                tool="query_sql",
                decision=decision,  # type: ignore[arg-type]
                outcome=outcome,  # type: ignore[arg-type]
                arguments={"sql": "select 1"},
                subject="planted-subject-id",
                username="planted.user",
                client_id="planted-client",
            )
            asyncio.run(audit.LogAuditSink().write(record))
    finally:
        audit.logger.removeHandler(handler)
        audit.logger.setLevel(level)
    return "".join(
        f"mcp-1  | 2026-11-30T21:00:00Z {line}\n" for line in stream.getvalue().splitlines()
    )


def test_real_audit_records_are_left_out(env: dict[str, str]) -> None:
    _installed(env)
    lines = _real_audit_lines()
    assert lines.count("planted.user") == 2
    (Path(env["STATE"]) / "logs").write_text(lines + "mcp-1  | 2026-11-30T21:00:01Z kept\n")
    result = _run(_block(*LOGS), env, "1.0.0")
    assert result.returncode == 0, result.stderr
    (saved,) = Path(env["HOME"]).glob("xomtra-logs-*.txt")
    assert saved.read_text() == "mcp-1  | 2026-11-30T21:00:01Z kept\n"


def test_failed_log_leaves_no_file(env: dict[str, str]) -> None:
    _installed(env)
    (Path(env["STATE"]) / "logs").write_text(SAMPLE)
    (Path(env["STATE"]) / "fail_logs").touch()
    result = _run(_block(*LOGS), env, "1.0.0")
    assert result.returncode != 0
    assert "ERROR" in result.stderr
    assert "Log of the last" not in result.stdout
    assert not list(Path(env["HOME"]).glob("xomtra-logs-*"))


def test_empty_log_is_not_an_error(env: dict[str, str]) -> None:
    _installed(env)
    (Path(env["STATE"]) / "logs").write_text(SAMPLE.splitlines()[2] + "\n")  # audit only
    result = _run(_block(*LOGS), env, "1.0.0")
    assert result.returncode == 0, result.stderr
    (saved,) = Path(env["HOME"]).glob("xomtra-logs-*.txt")
    assert saved.read_text() == ""


@pytest.mark.parametrize("marker", [LOGS, DIAGNOSTICS])
def test_no_installation_no_file(env: dict[str, str], marker: tuple[str, str]) -> None:
    result = _run(_block(*marker), env, "1.0.0")
    assert result.returncode != 0
    assert "No xomtra installation found" in result.stderr
    assert not list(Path(env["HOME"]).glob("xomtra-*"))


def test_diagnostics_block_saves_a_private_file(env: dict[str, str]) -> None:
    _installed(env)
    result = _run(_block(*DIAGNOSTICS), env, "1.0.0")
    assert result.returncode == 0, result.stderr
    (saved,) = Path(env["HOME"]).glob("xomtra-diagnostics-*")
    assert saved.suffix == ".json"
    assert saved.stat().st_mode & 0o777 == 0o600
    assert saved.read_text().strip() == '{"format": 1}'
    log = (Path(env["STATE"]) / "log").read_text()
    assert "docker compose exec -T admin xomtra-admin diagnostics" in log


def test_failed_diagnostics_leave_no_file(env: dict[str, str]) -> None:
    _installed(env)
    (Path(env["STATE"]) / "fail_exec").touch()
    result = _run(_block(*DIAGNOSTICS), env, "1.0.0")
    assert result.returncode != 0
    assert "ERROR" in result.stderr
    assert not list(Path(env["HOME"]).glob("xomtra-diagnostics-*"))


# --- Switch to Entra ID (switch-sign-in.md) ---------------------------------------------

ENTRA = ("switch-sign-in.md", "XOMTRA_ENTRA_CLIENT_SECRET")
TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SECRET = "Ab8Q~x.y_z-1234567890"


def _entra(
    env: dict[str, str], tid: str, cid: str, secret: str
) -> subprocess.CompletedProcess[str]:
    # The prompts read the terminal; here the answers come from the environment.
    block = (
        _block(*ENTRA)
        .replace("IFS= read -r TID < /dev/tty", 'TID="$IN_TID"')
        .replace("IFS= read -r CID < /dev/tty", 'CID="$IN_CID"')
        .replace("IFS= read -r S < /dev/tty", 'S="$IN_S"')
        .replace("stty ", ": stty ")
        .replace("/dev/tty", "/dev/null")
    )
    assert "read -r" not in block
    return _run(block, {**env, "IN_TID": tid, "IN_CID": cid, "IN_S": secret}, "1.0.0")


def test_entra_switch_sets_four_values_and_recreates_two_services(env: dict[str, str]) -> None:
    stack = _install(env)
    with (stack / ".env").open("a") as f:
        f.write("XOMTRA_AUTH_MODE=ha\nXOMTRA_LOCAL_HOST=xomtra.home.arpa\n")
    before = (stack / ".env").read_text()
    log = Path(env["STATE"]) / "log"
    log.write_text("")
    result = _entra(env, TENANT, CLIENT, SECRET)
    assert result.returncode == 0, result.stderr
    lines = (stack / ".env").read_text().splitlines()
    assert "XOMTRA_AUTH_MODE=ha" not in lines
    assert lines.count("XOMTRA_AUTH_MODE=entra") == 1
    assert f"XOMTRA_ENTRA_TENANT_ID={TENANT}" in lines
    assert f"XOMTRA_ENTRA_CLIENT_ID={CLIENT}" in lines
    assert f"XOMTRA_ENTRA_CLIENT_SECRET={SECRET}" in lines
    assert "XOMTRA_LOCAL_HOST=xomtra.home.arpa" in lines
    assert (stack / ".env").stat().st_mode & 0o777 == 0o600
    backups = list(stack.glob(".env.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text() == before
    assert backups[0].stat().st_mode & 0o777 == 0o600
    calls = log.read_text().splitlines()
    assert "docker compose up -d --wait --no-deps mcp admin" in calls
    assert not [c for c in calls if "force-recreate" in c or c == "docker compose up -d"]
    assert calls[-1] == "docker compose exec admin xomtra-admin setup-link"
    assert SECRET not in result.stdout + result.stderr


def test_entra_switch_twice_keeps_one_value_each(env: dict[str, str]) -> None:
    stack = _install(env)
    assert _entra(env, TENANT, CLIENT, SECRET).returncode == 0
    assert _entra(env, TENANT, CLIENT, "Other~secret.value_2").returncode == 0
    text = (stack / ".env").read_text()
    assert text.count("XOMTRA_ENTRA_CLIENT_SECRET=") == 1
    assert "XOMTRA_ENTRA_CLIENT_SECRET=Other~secret.value_2" in text


@pytest.mark.parametrize(
    ("tid", "cid", "secret"),
    [
        ("common", CLIENT, SECRET),
        ("-" * 36, CLIENT, SECRET),
        (TENANT, "not-an-id", SECRET),
        (TENANT, CLIENT, ""),
        (TENANT, CLIENT, "has space"),
        (TENANT, CLIENT, "has$dollar"),
        (f"{TENANT}\nXOMTRA_AUTH_MODE=none", CLIENT, SECRET),
    ],
)
def test_entra_switch_refuses_bad_input_and_changes_nothing(
    env: dict[str, str], tid: str, cid: str, secret: str
) -> None:
    stack = _install(env)
    before = (stack / ".env").read_text()
    log = Path(env["STATE"]) / "log"
    log.write_text("")
    result = _entra(env, tid, cid, secret)
    assert result.returncode != 0
    assert (stack / ".env").read_text() == before
    assert not list(stack.glob(".env.bak-*"))
    assert "compose up" not in log.read_text()


def test_entra_switch_without_installation(env: dict[str, str]) -> None:
    result = _entra(env, TENANT, CLIENT, SECRET)
    assert result.returncode != 0
    assert "No xomtra installation found" in result.stderr


def test_entra_switch_refuses_containers_from_two_directories(env: dict[str, str]) -> None:
    stack = _install(env)
    before = (stack / ".env").read_text()
    (Path(env["STATE"]) / "dir").write_text(f"{stack}\n/root/xomtra/deploy/compose\n")
    log = Path(env["STATE"]) / "log"
    log.write_text("")
    result = _entra(env, TENANT, CLIENT, SECRET)
    assert result.returncode != 0
    assert "more than one directory" in result.stderr
    assert "/root/xomtra/deploy/compose" in result.stderr
    assert (stack / ".env").read_text() == before
    assert "compose up" not in log.read_text()


def test_entra_switch_refuses_the_secret_id(env: dict[str, str]) -> None:
    stack = _install(env)
    before = (stack / ".env").read_text()
    result = _entra(env, TENANT, CLIENT, CLIENT)
    assert result.returncode != 0
    assert "secret ID" in result.stderr
    assert (stack / ".env").read_text() == before


def test_entra_switch_restores_echo_on_interrupt() -> None:
    block = _block(*ENTRA)
    assert "trap 'stty echo < /dev/tty' EXIT" in block
    assert block.index("trap 'exit 130' INT TERM HUP") < block.index("stty -echo")


def test_entra_switch_keeps_a_last_line_without_newline(env: dict[str, str]) -> None:
    stack = _install(env)
    with (stack / ".env").open("a") as f:
        f.write("XOMTRA_LOCAL_HOST=xomtra.home.arpa")
    assert _entra(env, TENANT, CLIENT, SECRET).returncode == 0
    lines = (stack / ".env").read_text().splitlines()
    assert "XOMTRA_LOCAL_HOST=xomtra.home.arpa" in lines
    assert "XOMTRA_AUTH_MODE=entra" in lines


# --- Back to Home Assistant (switch-sign-in.md) ----------------------------------------

BACK = ("switch-sign-in.md", "XOMTRA_HA_URL in .env")
ENTRA_ENV = (
    "XOMTRA_AUTH_MODE=entra\n"
    f"XOMTRA_ENTRA_TENANT_ID={TENANT}\nXOMTRA_ENTRA_CLIENT_ID={CLIENT}\n"
    # A dummy value, not SECRET: the file is written as plain text like a real .env.
    "XOMTRA_ENTRA_CLIENT_SECRET=dummy\nXOMTRA_LOCAL_HOST=xomtra.home.arpa\n"
)


def test_back_to_ha_removes_entra_and_recreates_two_services(env: dict[str, str]) -> None:
    stack = _install(env)
    with (stack / ".env").open("a") as f:
        f.write(ENTRA_ENV)
    before = (stack / ".env").read_text()
    log = Path(env["STATE"]) / "log"
    log.write_text("")
    result = _run(_block(*BACK), env, "1.0.0")
    assert result.returncode == 0, result.stderr
    text = (stack / ".env").read_text()
    assert "XOMTRA_AUTH_MODE" not in text
    assert "XOMTRA_ENTRA_" not in text
    assert "XOMTRA_LOCAL_HOST=xomtra.home.arpa" in text.splitlines()
    assert (stack / ".env").stat().st_mode & 0o777 == 0o600
    (backup,) = stack.glob(".env.bak-*")
    assert backup.read_text() == before
    assert backup.stat().st_mode & 0o777 == 0o600
    calls = log.read_text().splitlines()
    assert "docker compose up -d --wait --no-deps mcp admin" in calls
    assert not [c for c in calls if "force-recreate" in c or c == "docker compose up -d"]
    assert calls[-1] == "docker compose exec admin xomtra-admin setup-link"


def test_back_to_ha_in_public_mode_needs_the_ha_url(env: dict[str, str]) -> None:
    stack = _install(env)
    with (stack / ".env").open("a") as f:
        f.write("XOMTRA_ACCESS_MODE=public\nXOMTRA_HA_URL=\n" + ENTRA_ENV)
    before = (stack / ".env").read_text()
    log = Path(env["STATE"]) / "log"
    log.write_text("")
    result = _run(_block(*BACK), env, "1.0.0")
    assert result.returncode != 0
    assert "XOMTRA_HA_URL" in result.stderr
    assert (stack / ".env").read_text() == before
    assert not list(stack.glob(".env.bak-*"))
    assert "compose up" not in log.read_text()
    with (stack / ".env").open("a") as f:
        f.write("XOMTRA_HA_URL=http://homeassistant.local:8123\n")
    assert _run(_block(*BACK), env, "1.0.0").returncode == 0
    assert "XOMTRA_HA_URL=http://homeassistant.local:8123" in (stack / ".env").read_text()


def test_back_to_ha_without_installation(env: dict[str, str]) -> None:
    result = _run(_block(*BACK), env, "1.0.0")
    assert result.returncode != 0
    assert "No xomtra installation found" in result.stderr


# --- The Cloudflare token block (claude-connector.md) --------------------------------------

CF_CURL = r"""#!/bin/sh
# Accepts the token "good"; $STATE/zones holds how many zones it sees.
h=$(cat)
[ -f "$STATE/offline" ] && exit 6
case "$h" in "Authorization: Bearer good") ;; *) echo '{"success":false}'; exit 0 ;; esac
case "$*" in
  */user/tokens/verify) echo '{"result":{"status":"active"}}' ;;
  */zones) echo "{\"result_info\":{\"count\":1,\"total_count\":$(cat "$STATE/zones")}}" ;;
esac
"""


def _token_run(
    env: dict[str, str], token: str, zones: int, mode: str, offline: bool = False
) -> tuple[int, str, str]:
    """Runs the block in a pty; returns the exit code, .env and the terminal output."""
    script = shutil.which("script")
    if not script:
        pytest.skip("needs script(1) for a terminal")
    stubs = Path(env["PATH"].split(":")[0])
    (stubs / "curl").write_text(CF_CURL)
    state = Path(env["STATE"])
    stack = Path(env["HOME"]) / "xomtra/deploy/compose"
    stack.mkdir(parents=True, exist_ok=True)
    (state / "dir").write_text(f"{stack}\n")
    (state / "zones").write_text(str(zones))
    if offline:
        (state / "offline").write_text("")
    (stack / ".env").write_text(f"XOMTRA_ACCESS_MODE={mode}\nCLOUDFLARE_API_TOKEN=old\n")
    block_file = Path(env["ROOT"]) / "token.sh"
    block_file.write_text(_block("claude-connector.md", "tokens/verify"))
    proc = subprocess.run(  # noqa: S603
        [script, "-qec", f"bash {block_file}", "/dev/null"],
        input=f"{token}\n",
        text=True,
        capture_output=True,
        env=env,
        check=False,
        timeout=20,
    )
    return proc.returncode, (stack / ".env").read_text(), proc.stdout


def test_token_block_saves_a_good_token_and_restarts_caddy(env: dict[str, str]) -> None:
    code, dotenv, _ = _token_run(env, "good", 1, "public")
    assert code == 0
    assert dotenv == "XOMTRA_ACCESS_MODE=public\nCLOUDFLARE_API_TOKEN=good\n"
    stack = Path(env["HOME"]) / "xomtra/deploy/compose"
    assert (stack / ".env").stat().st_mode & 0o777 == 0o600
    assert "docker compose up -d caddy" in (Path(env["STATE"]) / "log").read_text()


@pytest.mark.parametrize("mode", ["local", '"public" '])
def test_token_block_recreates_caddy_in_any_mode(env: dict[str, str], mode: str) -> None:
    # After a Roll the running Caddy must get the new token whatever the mode line says.
    code, dotenv, _ = _token_run(env, "good", 1, mode)
    assert code == 0
    assert "CLOUDFLARE_API_TOKEN=good" in dotenv
    assert "docker compose up -d caddy" in (Path(env["STATE"]) / "log").read_text()


@pytest.mark.parametrize(
    ("token", "zones", "offline", "message"),
    [
        ("bad", 1, False, "does not accept the token"),
        ("good", 0, False, "sees no zone"),
        ("good", 2, False, "sees 2 zones"),
        ("good", 1, True, "cannot reach api.cloudflare.com"),
    ],
)
def test_token_block_refuses_and_leaves_env_alone(
    env: dict[str, str], token: str, zones: int, offline: bool, message: str
) -> None:
    code, dotenv, out = _token_run(env, token, zones, "public", offline=offline)
    assert code != 0
    assert message in out
    assert dotenv == "XOMTRA_ACCESS_MODE=public\nCLOUDFLARE_API_TOKEN=old\n"
    assert "compose up" not in (Path(env["STATE"]) / "log").read_text()


def test_ranges_block_replaces_the_line_and_recreates_caddy(env: dict[str, str]) -> None:
    stack = Path(env["HOME"]) / "xomtra/deploy/compose"
    stack.mkdir(parents=True)
    (Path(env["STATE"]) / "dir").write_text(f"{stack}\n")
    (stack / ".env").write_text("CLAUDE_IP_RANGES=192.0.2.0/24\nA=1")  # no final newline
    proc = _run(_block("claude-connector.md", "R='"), env, "0.0.0")
    assert proc.returncode == 0, proc.stderr
    text = (stack / ".env").read_text()
    assert "192.0.2.0/24" not in text
    assert "CLAUDE_IP_RANGES=160.79.104.0/21 153.61.208.0/20\n" in text
    assert text.startswith("A=1\nCLAUDE_IP_RANGES=")
    assert text.count("CLAUDE_IP_RANGES=") == 1
    assert "docker compose up -d caddy" in (Path(env["STATE"]) / "log").read_text()


def test_docs_ranges_match_in_the_guide() -> None:
    # The block and the .env example in step 2 show the same ranges.
    text = (REPO / "docs/setup/claude-connector.md").read_text(encoding="utf-8")
    block = re.search(r"^R='([^']*)'$", text, re.MULTILINE)
    assert block
    assert text.count(f"CLAUDE_IP_RANGES={block.group(1)}\n") == 2


@pytest.mark.parametrize(
    "ranges", ["0.0.0.0/0", "::/0", "0.0.0.0/1 128.0.0.0/1", "1.2.3.4", "a", "/", "1.2.3.0/99", ""]
)
def test_ranges_block_refuses_wide_or_broken_ranges(env: dict[str, str], ranges: str) -> None:
    stack = Path(env["HOME"]) / "xomtra/deploy/compose"
    stack.mkdir(parents=True)
    (Path(env["STATE"]) / "dir").write_text(f"{stack}\n")
    (stack / ".env").write_text("CLAUDE_IP_RANGES=192.0.2.0/24\n")
    block = re.sub(
        r"^R='[^']*'$", f"R='{ranges}'", _block("claude-connector.md", "R='"), flags=re.M
    )
    proc = _run(block, env, "0.0.0")
    assert proc.returncode != 0
    assert (stack / ".env").read_text() == "CLAUDE_IP_RANGES=192.0.2.0/24\n"
    assert "compose up" not in (Path(env["STATE"]) / "log").read_text()


def test_ranges_block_accepts_ipv6_and_normalises_spaces(env: dict[str, str]) -> None:
    stack = Path(env["HOME"]) / "xomtra/deploy/compose"
    stack.mkdir(parents=True)
    (Path(env["STATE"]) / "dir").write_text(f"{stack}\n")
    block = re.sub(
        r"^R='[^']*'$",
        "R='  160.79.104.0/21   2607:6bc0::/48 '",
        _block("claude-connector.md", "R='"),
        flags=re.M,
    )
    proc = _run(block, env, "0.0.0")
    assert proc.returncode == 0, proc.stderr
    assert (stack / ".env").read_text() == "CLAUDE_IP_RANGES=160.79.104.0/21 2607:6bc0::/48\n"
