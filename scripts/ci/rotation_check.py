"""Checks of the workflow ``rotation-smoke``: passwords in logs, passwords of the roles.

Runs inside the MCP image as root (only root reads ``master.env``), with the secrets
volume on ``/secrets``. It never prints a password: names, files and counts only.

    rotation_check.py scan LOG_DIR            no secret of the installation in any log
    rotation_check.py roles RETIRED_FILE      the roles take the passwords of master.env
                                              and refuse those of RETIRED_FILE
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path

import psycopg2

SECRETS = Path("/secrets")
#: Every state of master.env the run went through; a copy that exists is read as well.
MASTERS = ("master.env", "master.env.bak", "master.env.rotated")
ROLES = {
    "ducklake": "DUCKLAKE_PG_PASSWORD",
    "ducklake_reader": "DUCKLAKE_READER_PG_PASSWORD",
}
#: A password-shaped token (N467-7), in case a value was changed on its way to the log.
PATTERN = re.compile(r"password=|postgres(ql)?://[^ ]+:[^ ]+@", re.IGNORECASE)


def values(path: Path) -> dict[str, str]:
    pairs = (line.partition("=") for line in path.read_text(encoding="utf-8").splitlines())
    return {key: value.strip("'\"") for key, sep, value in pairs if sep}


def scan(log_dir: Path, secrets: Path = SECRETS) -> list[str]:
    """What is wrong with the logs; empty means they may be shown."""
    current = values(secrets / "master.env")
    missing = [key for key in ROLES.values() if not current.get(key)]
    if missing:
        return [f"master.env has no {key}: nothing to look for" for key in missing]
    known = {
        (key, value)
        for name in MASTERS
        if (secrets / name).exists()
        for key, value in values(secrets / name).items()
        if value
    }
    files = sorted(p for p in log_dir.iterdir() if p.is_file())
    if not any(p.stat().st_size for p in files):
        return ["there is no log to look at"]
    problems = set()
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        problems |= {f"{path.name}: value of {key}" for key, value in known if value in text}
        hits = sum(1 for line in text.splitlines() if PATTERN.search(line))
        if hits:
            problems.add(f"{path.name}: {hits} line(s) with a password-shaped token")
    return sorted(problems)


def accepts(role: str, password: str) -> bool:
    """Whether Postgres lets the role in; any other failure than the password is raised."""
    try:
        psycopg2.connect(
            host="postgres", dbname="ducklake", user=role, password=password, connect_timeout=10
        ).close()
    except psycopg2.OperationalError as err:
        if "password authentication failed" in str(err):
            return False
        raise
    return True


def roles(
    retired: Path, secrets: Path = SECRETS, login: Callable[[str, str], bool] = accepts
) -> list[str]:
    """What is wrong with the passwords of both catalog roles."""
    current, old = values(secrets / "master.env"), values(retired)
    problems = []
    for role, key in ROLES.items():
        if not login(role, current[key]):
            problems.append(f"{role} refuses the password of master.env")
        if login(role, old[key]):
            problems.append(f"{role} still takes the retired password")
    return problems


def main(argv: list[str]) -> int:
    command, path = argv
    checks: dict[str, Callable[[Path], list[str]]] = {"scan": scan, "roles": roles}
    problems = checks[command](Path(path))
    for problem in problems:
        print(f"{command}: {problem}", file=sys.stderr)
    if not problems:
        print(f"{command}: ok")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
