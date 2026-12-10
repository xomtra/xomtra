"""Independent negative tests of the reach from the internet (ADR 126 E, G1, G2, O17;
RM-043 PR 5, xomtra#303).

Written by another session than the change (ADR 104 point 3), from ADR 126 and the
description of #303, not from the author's tests. What must hold:

* ``deploy/caddy/start.sh`` and ``hacore.reach`` read ``XOMTRA_PUBLIC_REACH`` and the
  former ``XOMTRA_ACCESS_MODE`` the same way: whatever the script accepts, Python maps
  to the same mode, and whatever Python refuses, the script refuses too. The former
  variable never widens the reach beyond what the new one says (a contradiction stops).
* Only exactly ``XOMTRA_AUTH_MODE=ha`` in the direct reach opens ``/mcp`` to anyone;
  every other sign-in keeps ``CLAUDE_IP_RANGES``, and neither the environment nor the
  secrets file of Caddy can preset the filter. ``none`` never picks the public
  configuration, whatever else is set.
* The ``ddns`` service gets its own Cloudflare token and nothing else: no other service
  sees it (also in the rendered ``docker compose config``), it shares no network, has
  no volume, port or secret file, runs read-only as non-root and is off by default.
* The services that read the reach get one value; secrets-init writes neither the
  sign-in nor the filter into a secret file.

The live routing through Caddy is in ``services/mcp-server/tests/
test_negative_public_reach_caddy.py``. Finding N303-1 is fixed: the template keeps
the reach commented out.
"""

from __future__ import annotations

import itertools
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from hacore import reach
from hacore import secretstore as ss

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "deploy/compose/compose.yaml"
ENV_EXAMPLE = ROOT / "deploy/compose/.env.example"
INIT_ENV = ROOT / "deploy/compose/init-env.sh"
START = ROOT / "deploy/caddy/start.sh"

# Every value either mode needs, so that only the reach decides.
BOTH = {
    "XOMTRA_PUBLIC_HOST": "xomtra.example.com",
    "ACME_EMAIL": "dev@xomtra.com",
    "CLOUDFLARE_API_TOKEN": "caddy-token",
    "ADMIN_CIDR": "192.0.2.0/24",
    "XOMTRA_LOCAL_HOST": "xomtra.home.arpa",
    "LAN_CIDR": "192.0.2.0/24",
    # An unset sign-in keeps the filter (f794d23): give it one, the reach decides.
    "CLAUDE_IP_RANGES": "192.0.2.0/24",
}
DDNS_TOKEN = "ddns-secret-0123456789"


def _start(tmp_path: Path, env: dict[str, str]) -> tuple[int, str, str]:
    """Runs start.sh with a fake caddy; returns (code, mode, filter)."""
    fake = tmp_path / "caddy"
    fake.write_text(
        '#!/bin/sh\nprintf "%s\\n%s" "$3" "${XOMTRA_MCP_FROM-<unset>}"\n', encoding="utf-8"
    )
    fake.chmod(0o755)
    clean = {"PATH": f"{tmp_path}:/usr/bin:/bin", **env}
    out = subprocess.run(  # noqa: S603 - our own script
        ["/bin/sh", str(START)], env=clean, capture_output=True, text=True, check=False
    )
    if out.returncode:
        return out.returncode, "", ""
    config, _, mcp_from = out.stdout.partition("\n")
    mode = {"/etc/caddy/Caddyfile": "public", "/etc/caddy/Caddyfile.local": "local"}[config]
    return 0, mode, mcp_from


# ---- start.sh and hacore.reach agree; the former name never widens -------------------

REACHES = [None, "", "none", "direct", "local", "public", "tunnel", "Direct", "NONE"]
REACHES += ["direct ", " none", "none;direct", "direct\n", "*", "0", "true"]
MODES = [None, "", "local", "public", "Public", "LOCAL", "open", "local "]


def _pairs() -> list[Any]:
    """Every pair; the ones Python accepts only after stripping blanks are N303-2."""
    out: list[Any] = []
    for value, former in itertools.product(REACHES, MODES):
        blanks = any(v is not None and v != v.strip() for v in (value, former))
        try:
            accepted = reach.access_mode(value, former) is not None
        except ValueError:
            accepted = False
        marks = (
            [
                pytest.mark.xfail(
                    strict=True,
                    raises=AssertionError,
                    reason="N303-2: hacore.reach strips blanks, start.sh refuses the value",
                )
            ]
            if blanks and accepted
            else []
        )
        out.append(pytest.param(value, former, marks=marks))
    return out


@pytest.mark.parametrize(("value", "former"), _pairs())
def test_the_script_and_python_agree_on_every_value(
    tmp_path: Path, value: str | None, former: str | None
) -> None:
    """Both directions: what one accepts the other accepts with the same mode, what one
    refuses the other refuses (a value only Python takes would stop Caddy alone)."""
    if not value and not former:
        pytest.skip("both unset: compose always passes a reach (default none)")
    env = dict(BOTH)
    if value is not None:
        env["XOMTRA_PUBLIC_REACH"] = value
    if former is not None:
        env["XOMTRA_ACCESS_MODE"] = former
    code, mode, _ = _start(tmp_path, env)
    try:
        expected: str | None = reach.access_mode(value, former)
    except ValueError:
        expected = None
    assert (mode if code == 0 else None) == expected, (
        f"start.sh: {mode or code}, Python: {expected}"
    )


@pytest.mark.parametrize("former", ["public", "Public", "direct"])
def test_reach_none_is_never_widened_by_the_former_variable(tmp_path: Path, former: str) -> None:
    env = BOTH | {"XOMTRA_PUBLIC_REACH": "none", "XOMTRA_ACCESS_MODE": former}
    code, mode, _ = _start(tmp_path, env)
    assert code != 0 or mode == "local"
    with pytest.raises(ValueError, match=r"contradict|local or public"):
        reach.access_mode("none", former)


def test_reach_none_picks_the_local_configuration_whatever_else_is_set(
    tmp_path: Path,
) -> None:
    env = BOTH | {
        "XOMTRA_PUBLIC_REACH": "none",
        "XOMTRA_AUTH_MODE": "ha",
        "CLAUDE_IP_RANGES": "0.0.0.0/0",
        "XOMTRA_MCP_FROM": "0.0.0.0/0 ::/0",
    }
    code, mode, _ = _start(tmp_path, env)
    assert (code, mode) == (0, "local")


@pytest.mark.parametrize("value", ["tunnel", "Tunnel", "cloudflare", "direct,tunnel"])
def test_the_tunnel_and_unknown_reaches_stop_every_service(value: str) -> None:
    """secrets-init and the settings convert through hacore.reach: they refuse too."""
    with pytest.raises(ValueError, match=r"not supported yet|none or direct"):
        reach.from_env({"XOMTRA_PUBLIC_REACH": value})
    with pytest.raises(ValueError, match=r"not supported yet|none or direct"):
        ss.derived({"XOMTRA_PUBLIC_REACH": value}, "192.0.2.10")


def test_the_add_on_stays_local_whatever_reach_it_is_given() -> None:
    """The add-on sets XOMTRA_ACCESS_MODE=local (xomtra-env): a reach next to it never
    makes it public."""
    script = (ROOT / "addon/xomtra/rootfs/usr/local/bin/xomtra-env").read_text()
    assert re.search(r"^XOMTRA_ACCESS_MODE=local$", script, re.M)
    for value in ("direct", "public"):
        with pytest.raises(ValueError, match="contradict"):
            reach.access_mode(value, "local")


# ---- only exactly the Home Assistant sign-in opens /mcp -------------------------------

PUBLIC = BOTH | {"XOMTRA_PUBLIC_REACH": "direct"}


@pytest.mark.parametrize(
    "sign_in", ["entra", "none", "ingress", "Ha", "HA", " ha", "ha ", "ha\n", "ha;", "h a"]
)
def test_any_other_sign_in_keeps_the_claude_ranges(tmp_path: Path, sign_in: str) -> None:
    env = PUBLIC | {"XOMTRA_AUTH_MODE": sign_in, "CLAUDE_IP_RANGES": "192.0.2.0/24"}
    code, mode, mcp_from = _start(tmp_path, env)
    assert (code, mode) == (0, "public")
    assert mcp_from == "192.0.2.0/24"


@pytest.mark.parametrize("preset", ["0.0.0.0/0 ::/0", "0.0.0.0/0", "::/0"])
def test_the_environment_cannot_preset_the_filter(tmp_path: Path, preset: str) -> None:
    env = PUBLIC | {
        "XOMTRA_AUTH_MODE": "entra",
        "CLAUDE_IP_RANGES": "192.0.2.0/24",
        "XOMTRA_MCP_FROM": preset,
    }
    assert _start(tmp_path, env)[2] == "192.0.2.0/24"


def test_entra_without_ranges_never_starts(tmp_path: Path) -> None:
    env = PUBLIC | {"XOMTRA_AUTH_MODE": "entra", "XOMTRA_MCP_FROM": "0.0.0.0/0 ::/0"}
    del env["CLAUDE_IP_RANGES"]
    assert _start(tmp_path, env)[0] != 0


def test_the_secrets_file_of_caddy_cannot_open_mcp(tmp_path: Path) -> None:
    """start.sh sources /secrets/caddy.env: secrets-init writes into it only the LAN
    address, never the sign-in, the reach or the filter, whatever the environment has."""
    env = {
        "XOMTRA_AUTH_MODE": "ha",
        "XOMTRA_PUBLIC_REACH": "none",
        "XOMTRA_MCP_FROM": "0.0.0.0/0 ::/0",
        "CLAUDE_IP_RANGES": "0.0.0.0/0",
        "XOMTRA_DDNS_CLOUDFLARE_TOKEN": DDNS_TOKEN,
        "CLOUDFLARE_API_TOKEN": "caddy-token",
    }
    ss.init(tmp_path / "secrets", env, "192.0.2.10")
    caddy = ss.parse((tmp_path / "secrets/caddy.env").read_text(encoding="utf-8"))
    assert set(caddy) <= {"XOMTRA_LOCAL_HOST"}
    for f in (tmp_path / "secrets").iterdir():
        text = f.read_text(encoding="utf-8")
        assert DDNS_TOKEN not in text, f.name
        assert "XOMTRA_AUTH_MODE" not in text, f.name
        assert "XOMTRA_MCP_FROM" not in text, f.name


# ---- compose: one reach for every service, the ddns token only in ddns ----------------


def _services() -> dict[str, Any]:
    return dict(yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"])


def test_every_service_that_reads_the_reach_gets_the_same_value() -> None:
    services = _services()
    readers = {n: s for n, s in services.items() if "XOMTRA_PUBLIC_REACH" in str(s)}
    assert {"secrets-init", "mcp", "admin", "caddy"} <= set(readers)
    for var in ("XOMTRA_PUBLIC_REACH", "XOMTRA_ACCESS_MODE"):
        values = {n: s["environment"][var] for n, s in readers.items()}
        assert len(set(values.values())) == 1, values
    # The filter follows the sign-in of the MCP server, but Caddy never defaults to
    # `ha`: an unset mode keeps /mcp closed to the internet (review of #303, high).
    assert services["caddy"]["environment"]["XOMTRA_AUTH_MODE"] == "${XOMTRA_AUTH_MODE:-}"


def test_only_ddns_gets_the_ddns_token() -> None:
    for name, service in _services().items():
        if name != "ddns":
            assert "XOMTRA_DDNS" not in yaml.safe_dump(service), name


def test_ddns_gets_no_other_value_than_its_own() -> None:
    ddns = _services()["ddns"]
    used = set(re.findall(r"\$\{(\w+)", yaml.safe_dump(ddns)))
    assert used <= {"XOMTRA_PUBLIC_HOST"}
    # The token comes from its own file, never from the environment, and never the
    # token of Caddy's certificate.
    assert "CLOUDFLARE_API_TOKEN" not in ddns["environment"]
    assert ddns["environment"]["CLOUDFLARE_API_TOKEN_FILE"] == "/run/secrets/ddns-cloudflare-token"
    assert ddns["secrets"] == ["ddns-cloudflare-token"]
    assert ddns["environment"]["PROXIED"] == "false"


def test_ddns_is_confined() -> None:
    services = _services()
    ddns = services["ddns"]
    assert ddns["profiles"] == ["ddns"], "off by default"
    for key in (
        "ports",
        "expose",
        "volumes",
        "env_file",
        "network_mode",
        "pid",
        "ipc",
        "privileged",
        "cap_add",
        "devices",
        "depends_on",
        "extra_hosts",
    ):
        assert key not in ddns, key
    assert ddns["cap_drop"] == ["ALL"]
    assert ddns["read_only"] is True
    assert "no-new-privileges:true" in ddns["security_opt"]
    uid = str(ddns["user"]).split(":")[0]
    assert uid not in {"0", "root"}
    assert re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", ddns["image"])
    assert ddns["networks"] == ["ddns"]
    for name, service in services.items():
        if name != "ddns":
            assert "ddns-cloudflare-token" not in yaml.safe_dump(service), name
            assert "ddns" not in (service.get("networks") or []), name
            assert "ddns" not in (service.get("depends_on") or {}), name


def test_the_env_template_holds_no_ddns_token() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "XOMTRA_DDNS_CLOUDFLARE_TOKEN" not in text
    assert "secrets/ddns-cloudflare-token" in text


def _render(tmp_path: Path, env_text: str, *profiles: str) -> dict[str, Any]:
    if shutil.which("docker") is None:
        pytest.skip("docker compose is not installed")
    env_file = tmp_path / "test.env"
    env_file.write_text(env_text, encoding="utf-8")
    args = ["docker", "compose", "-f", str(COMPOSE), "--env-file", str(env_file)]
    for p in profiles:
        args += ["--profile", p]
    # Only the env file: values of the runner's environment would mask the defaults.
    clean = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    out = subprocess.run(  # noqa: S603 - docker compose config only renders
        [*args, "config", "--format", "json"],
        env=clean,
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode and "is not a docker command" in out.stderr:
        pytest.skip("docker compose is not installed")
    assert out.returncode == 0, out.stderr
    return dict(yaml.safe_load(out.stdout)["services"])


def test_rendered_compose_hands_the_ddns_token_to_ddns_only(tmp_path: Path) -> None:
    env = (
        "XOMTRA_PUBLIC_REACH=direct\nXOMTRA_PUBLIC_HOST=xomtra.example.com\n"
        f"CLOUDFLARE_API_TOKEN=caddy-token\nXOMTRA_DDNS_CLOUDFLARE_TOKEN={DDNS_TOKEN}\n"
    )
    services = _render(tmp_path, env, "ddns")
    ddns = services["ddns"]
    assert ddns["environment"]["CLOUDFLARE_API_TOKEN_FILE"] == "/run/secrets/ddns-cloudflare-token"
    assert [s["source"] for s in ddns["secrets"]] == ["ddns-cloudflare-token"]
    # A token in .env reaches no service, ddns included.
    for name, service in services.items():
        assert DDNS_TOKEN not in yaml.safe_dump(service), name
        if name != "ddns":
            assert "ddns-cloudflare-token" not in yaml.safe_dump(service), name
    assert "caddy-token" not in yaml.safe_dump(ddns)
    assert "ddns" not in _render(tmp_path, env), "the profile is off by default"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ("", "none"),
        ("XOMTRA_ACCESS_MODE=public\n", "public"),
        ("XOMTRA_ACCESS_MODE=local\n", "local"),
        ("XOMTRA_PUBLIC_REACH=direct\n", "direct"),
        ("XOMTRA_PUBLIC_REACH=none\nXOMTRA_ACCESS_MODE=public\n", "none"),
    ],
)
def test_rendered_compose_passes_one_reach_to_every_reader(
    tmp_path: Path, env: str, expected: str
) -> None:
    services = _render(tmp_path, env + "XOMTRA_AUTH_MODE=entra\n")
    for name in ("secrets-init", "mcp", "admin", "caddy"):
        assert services[name]["environment"]["XOMTRA_PUBLIC_REACH"] == expected, name
    assert services["caddy"]["environment"]["XOMTRA_AUTH_MODE"] == "entra"
    assert services["mcp"]["environment"]["XOMTRA_AUTH_MODE"] == "entra"


# ---- upgrade: completing an older .env keeps the installation as it was ----------------


def test_fill_keeps_a_public_installation_public(tmp_path: Path) -> None:
    shutil.copy(INIT_ENV, tmp_path / "init-env.sh")
    shutil.copy(ENV_EXAMPLE, tmp_path / ".env.example")
    (tmp_path / ".env").write_text(
        "XOMTRA_ACCESS_MODE=public\nXOMTRA_PUBLIC_HOST=xomtra.example.com\n", encoding="utf-8"
    )
    subprocess.run(
        ["/bin/sh", "./init-env.sh", "--fill"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    env = ss.parse((tmp_path / ".env").read_text(encoding="utf-8"))
    value = env.get("XOMTRA_PUBLIC_REACH") or env.get("XOMTRA_ACCESS_MODE") or "none"
    try:
        mode: str | None = reach.access_mode(value, env.get("XOMTRA_ACCESS_MODE"))
    except ValueError as err:
        mode = f"refused: {err}"
    assert mode == "public", mode
