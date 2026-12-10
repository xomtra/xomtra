"""Who reaches /mcp through Caddy in the public mode (ADR 126 E, RM-043 PR 5).

deploy/caddy/start.sh is run with a fake ``caddy`` that prints what Caddy would get."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[3]
START = ROOT / "deploy/caddy/start.sh"
PUBLIC = {
    "XOMTRA_ACCESS_MODE": "public",
    "XOMTRA_PUBLIC_HOST": "xomtra.example.com",
    "ACME_EMAIL": "dev@xomtra.com",
    "CLOUDFLARE_API_TOKEN": "t",
    "ADMIN_CIDR": "192.168.0.0/16",
}
# The new name written in .env: compose hands it over unchanged, never derived.
DIRECT = {**PUBLIC, "XOMTRA_PUBLIC_REACH": "direct", "XOMTRA_PUBLIC_REACH_WRITTEN": "direct"}


def _start(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    fake = tmp_path / "caddy"
    fake.write_text('#!/bin/sh\necho "from=$XOMTRA_MCP_FROM config=$3"\n')
    fake.chmod(0o755)
    clean = {"PATH": f"{tmp_path}:{os.environ['PATH']}", **env}
    return subprocess.run(  # noqa: S603 - our own script
        ["/bin/sh", str(START)], env=clean, capture_output=True, text=True, check=False
    )


def test_home_assistant_sign_in_opens_mcp_to_any_client(tmp_path: Path) -> None:
    out = _start(tmp_path, **{**DIRECT, "XOMTRA_ACCESS_MODE": ""}, XOMTRA_AUTH_MODE="ha")
    assert out.returncode == 0, out.stderr
    assert "from=0.0.0.0/0 ::/0 config=/etc/caddy/Caddyfile" in out.stdout


@pytest.mark.parametrize(
    "written", [{}, {"XOMTRA_PUBLIC_REACH": "public"}, {"XOMTRA_PUBLIC_REACH_WRITTEN": "public"}]
)
def test_an_upgrade_with_the_old_name_keeps_the_filter(
    tmp_path: Path, written: dict[str, str]
) -> None:
    """No opening without a switch (review of #303, high): XOMTRA_ACCESS_MODE=public
    with the Home Assistant sign-in keeps CLAUDE_IP_RANGES until the owner writes
    XOMTRA_PUBLIC_REACH=direct."""
    refused = _start(tmp_path, **PUBLIC, **written, XOMTRA_AUTH_MODE="ha")
    assert refused.returncode != 0
    assert "requires CLAUDE_IP_RANGES" in refused.stderr
    assert "write XOMTRA_PUBLIC_REACH=direct" in refused.stderr
    kept = _start(
        tmp_path, **PUBLIC, **written, XOMTRA_AUTH_MODE="ha", CLAUDE_IP_RANGES="192.0.2.0/24"
    )
    assert kept.returncode == 0, kept.stderr
    assert "from=192.0.2.0/24 " in kept.stdout


def test_a_derived_reach_never_opens(tmp_path: Path) -> None:
    """Compose derives XOMTRA_PUBLIC_REACH from the old name; only the written one opens."""
    env = {**DIRECT, "XOMTRA_PUBLIC_REACH_WRITTEN": "", "CLAUDE_IP_RANGES": "192.0.2.0/24"}
    out = _start(tmp_path, **env, XOMTRA_AUTH_MODE="ha")
    assert out.returncode == 0, out.stderr
    assert "from=192.0.2.0/24 " in out.stdout


def test_an_unset_sign_in_keeps_the_filter(tmp_path: Path) -> None:
    """Fail-closed: compose always passes the sign-in; without it nothing opens."""
    out = _start(tmp_path, **PUBLIC)
    assert out.returncode != 0
    assert "requires CLAUDE_IP_RANGES" in out.stderr


def test_neither_reach_nor_mode_is_refused(tmp_path: Path) -> None:
    base = {k: v for k, v in PUBLIC.items() if k != "XOMTRA_ACCESS_MODE"}
    out = _start(tmp_path, **base, XOMTRA_AUTH_MODE="ha")
    assert out.returncode != 0
    assert "Set XOMTRA_PUBLIC_REACH" in out.stderr


def test_opening_is_announced(tmp_path: Path) -> None:
    out = _start(tmp_path, **DIRECT, XOMTRA_AUTH_MODE="ha")
    assert "answer any client" in out.stderr


def test_claude_ranges_are_ignored_with_a_warning(tmp_path: Path) -> None:
    out = _start(tmp_path, **DIRECT, XOMTRA_AUTH_MODE="ha", CLAUDE_IP_RANGES="192.0.2.0/24")
    assert "from=0.0.0.0/0 ::/0" in out.stdout
    assert "CLAUDE_IP_RANGES is ignored" in out.stderr


@pytest.mark.parametrize("mode", ["entra", "none", "HA", "ha ", "x", ""])
def test_any_other_sign_in_keeps_the_claude_filter(tmp_path: Path, mode: str) -> None:
    """Fail-closed: only exactly ``ha`` opens /mcp; Entra connectors are not in the
    model of pending connectors yet (PR 2e)."""
    refused = _start(tmp_path, **DIRECT, XOMTRA_AUTH_MODE=mode)
    assert refused.returncode != 0
    assert "requires CLAUDE_IP_RANGES" in refused.stderr
    kept = _start(tmp_path, **DIRECT, XOMTRA_AUTH_MODE=mode, CLAUDE_IP_RANGES="192.0.2.0/24")
    assert kept.returncode == 0, kept.stderr
    assert "from=192.0.2.0/24 " in kept.stdout


def test_an_empty_filter_is_never_handed_to_caddy(tmp_path: Path) -> None:
    out = _start(tmp_path, **PUBLIC, XOMTRA_AUTH_MODE="entra", CLAUDE_IP_RANGES="")
    assert out.returncode != 0


def test_the_caddyfile_routes_mcp_by_the_start_script_only() -> None:
    text = (ROOT / "deploy/caddy/Caddyfile").read_text()
    # Only the MCP and OAuth paths are opened, never every path (review of #303, L1).
    assert (
        "@mcp_from {\n\t\tpath /mcp /mcp/* /token /register /revoke /.well-known/*\n"
        "\t\tremote_ip {$XOMTRA_MCP_FROM}\n\t}"
    ) in text
    # The open handle comes before the refusal of the same paths, and /admin before both.
    assert text.index("handle @admin {") < text.index("handle @mcp_from {")
    assert text.index("handle @mcp_from {") < text.index("handle @mcp_only {")
    assert "CLAUDE_IP_RANGES}" not in text
    # /admin stays behind ADMIN_CIDR, matched on the connection, never a header.
    assert "@admin_net remote_ip {$ADMIN_CIDR}" in text
    assert "client_ip" not in text


@pytest.mark.parametrize(
    ("env", "config"),
    [
        ({"XOMTRA_PUBLIC_REACH": "direct"}, "/etc/caddy/Caddyfile"),
        ({"XOMTRA_PUBLIC_REACH": "public", "XOMTRA_ACCESS_MODE": "public"}, "/etc/caddy/Caddyfile"),
        ({"XOMTRA_ACCESS_MODE": "public"}, "/etc/caddy/Caddyfile"),
    ],
)
def test_the_reach_picks_the_configuration(
    tmp_path: Path, env: dict[str, str], config: str
) -> None:
    base = {k: v for k, v in PUBLIC.items() if k != "XOMTRA_ACCESS_MODE"}
    out = _start(tmp_path, **base, **env, XOMTRA_AUTH_MODE="ha", CLAUDE_IP_RANGES="192.0.2.0/24")
    assert out.returncode == 0, out.stderr
    assert f"config={config}" in out.stdout


def test_reach_none_is_the_local_configuration(tmp_path: Path) -> None:
    out = _start(
        tmp_path,
        XOMTRA_PUBLIC_REACH="none",
        XOMTRA_LOCAL_HOST="xomtra.lan",
        LAN_CIDR="192.168.0.0/16",
        ADMIN_CIDR="192.168.0.0/16",
    )
    assert out.returncode == 0, out.stderr
    assert "config=/etc/caddy/Caddyfile.local" in out.stdout


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"XOMTRA_PUBLIC_REACH": "direct", "XOMTRA_ACCESS_MODE": "local"}, "contradict"),
        ({"XOMTRA_PUBLIC_REACH": "tunnel"}, "not supported yet"),
        ({"XOMTRA_PUBLIC_REACH": "everywhere"}, "none or direct"),
    ],
)
def test_a_wrong_reach_stops_caddy(tmp_path: Path, env: dict[str, str], message: str) -> None:
    base = {k: v for k, v in PUBLIC.items() if k != "XOMTRA_ACCESS_MODE"}
    out = _start(tmp_path, **base, **env)
    assert out.returncode != 0
    assert message in out.stderr


def test_settings_follow_the_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    from xomtra_mcp.admin.config import AdminSettings
    from xomtra_mcp.config import Settings

    monkeypatch.setenv("XOMTRA_AUTH_MODE", "none")
    monkeypatch.setenv("XOMTRA_PUBLIC_REACH", "none")
    assert Settings().access_mode == "local"
    assert AdminSettings().access_mode == "local"
    monkeypatch.setenv("XOMTRA_ACCESS_MODE", "public")
    with pytest.raises(ValueError, match="contradict"):
        Settings()
    with pytest.raises(ValueError, match="contradict"):
        AdminSettings()


def test_the_ddns_service_is_isolated() -> None:
    """ADR 126 G2: own network, no port, no volume, read-only, its token nowhere else."""
    import yaml

    compose = yaml.safe_load((ROOT / "deploy/compose/compose.yaml").read_text())
    ddns = compose["services"]["ddns"]
    assert ddns["profiles"] == ["ddns"]
    assert ddns["networks"] == ["ddns"]
    assert "ports" not in ddns
    assert "volumes" not in ddns
    assert ddns["read_only"] is True
    assert ddns["cap_drop"] == ["ALL"]
    assert ddns["environment"]["PROXIED"] == "false"
    assert ddns["environment"]["IP6_PROVIDER"] == "none"
    assert ddns["mem_limit"] == "64m"
    assert "@sha256:" in ddns["image"]
    others = [n for n, svc in compose["services"].items() if n != "ddns"]
    for name in others:
        svc = compose["services"][name]
        assert "ddns" not in (svc.get("networks") or [])
        # No other way to the token: no secret, volume, bind mount or variable names it.
        text = str(svc)
        assert "ddns-cloudflare-token" not in text
        assert "DDNS" not in text
        assert "./secrets" not in text
    # The token is a file, never in the environment (HLD 14).
    assert ddns["secrets"] == ["ddns-cloudflare-token"]
    assert "CLOUDFLARE_API_TOKEN" not in ddns["environment"]
    assert ddns["environment"]["CLOUDFLARE_API_TOKEN_FILE"] == "/run/secrets/ddns-cloudflare-token"


def test_compose_opens_mcp_only_for_a_written_sign_in() -> None:
    """The caddy service gets the sign-in only as written in .env: an unset one never
    becomes ``ha`` on its way to start.sh (review of #303, round 1)."""
    import yaml

    compose = yaml.safe_load((ROOT / "deploy/compose/compose.yaml").read_text())
    assert compose["services"]["caddy"]["environment"]["XOMTRA_AUTH_MODE"] == (
        "${XOMTRA_AUTH_MODE:-}"
    )
    # Only the new name as written opens /mcp, never the value derived from the old one.
    caddy = compose["services"]["caddy"]["environment"]
    assert caddy["XOMTRA_PUBLIC_REACH_WRITTEN"] == "${XOMTRA_PUBLIC_REACH:-}"
    for name, service in compose["services"].items():
        if name != "caddy":
            assert "XOMTRA_PUBLIC_REACH_WRITTEN" not in str(service), name
