"""Negative tests of the rotation smoke test (N467): it must turn red and stay silent.

The leaks and the passwords are made up; the workflow itself runs only on dispatch.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import psycopg2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/rotation_check.py"
WORKFLOW = ROOT / ".github/workflows/rotation-smoke.yml"

spec = importlib.util.spec_from_file_location("rotation_check", SCRIPT)
assert spec is not None
assert spec.loader is not None
rotation_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rotation_check)

OWNER, READER = "SyntheticOwnerNew0001", "SyntheticReaderNew0001"
OLD_OWNER, OLD_READER = "SyntheticOwnerOld0001", "SyntheticReaderOld0001"
OTHER = "SyntheticSettingsKey0001"
CLEAN = "secrets-init-1  | secrets-init: DUCKLAKE_PG_PASSWORD: generated\n"


def master(owner: str, reader: str) -> str:
    return (
        f"DUCKLAKE_PG_PASSWORD={owner}\nDUCKLAKE_READER_PG_PASSWORD={reader}\n"
        f"XOMTRA_SETTINGS_KEY={OTHER}\n"
    )


@pytest.fixture
def secrets(tmp_path: Path) -> Path:
    path = tmp_path / "secrets"
    path.mkdir()
    (path / "master.env").write_text(master(OWNER, READER))
    (path / "master.env.bak").write_text(master(OLD_OWNER, OLD_READER))
    return path


@pytest.fixture
def logs(tmp_path: Path) -> Path:
    path = tmp_path / "logs"
    path.mkdir()
    (path / "compose.log").write_text(CLEAN)
    return path


def test_the_status_lines_of_secrets_init_are_clean(secrets: Path, logs: Path) -> None:
    assert rotation_check.scan(logs, secrets) == []


@pytest.mark.parametrize("value", [OWNER, READER, OLD_OWNER, OLD_READER, OTHER])
@pytest.mark.parametrize(
    "line",
    [
        "postgres-1 | STATEMENT:  ALTER ROLE \"ducklake\" WITH LOGIN PASSWORD '{}'",
        '{{"password": "{}"}}',
        "DUCKLAKE_PG_PASSWORD: {}",
        "{}",
    ],
)
def test_a_leaked_value_is_found_in_any_shape_and_never_named(
    secrets: Path, logs: Path, line: str, value: str
) -> None:
    (logs / "transform.log").write_text(CLEAN + line.format(value) + "\n")
    problems = rotation_check.scan(logs, secrets)
    assert problems
    assert all(p.startswith("transform.log: value of ") for p in problems)
    assert value not in "".join(problems)


@pytest.mark.parametrize("line", ["PASSWORD=changed", "postgresql://ducklake:changed@postgres/x"])
def test_a_password_shaped_token_is_found_without_its_value(
    secrets: Path, logs: Path, line: str
) -> None:
    (logs / "compose.log").write_text(CLEAN + line + "\n")
    problems = rotation_check.scan(logs, secrets)
    assert problems == ["compose.log: 1 line(s) with a password-shaped token"]


@pytest.mark.parametrize("content", ["", "DUCKLAKE_PG_PASSWORD=\n", f"X={OTHER}\n"])
def test_a_scan_with_nothing_to_look_for_fails(secrets: Path, logs: Path, content: str) -> None:
    (secrets / "master.env").write_text(content)
    assert rotation_check.scan(logs, secrets)


def test_a_scan_of_no_logs_fails(secrets: Path, logs: Path) -> None:
    (logs / "compose.log").write_text("")
    assert rotation_check.scan(logs, secrets)
    (logs / "compose.log").unlink()
    assert rotation_check.scan(logs, secrets)


@pytest.mark.parametrize(
    ("valid", "problems"),
    [
        ({OWNER, READER}, 0),
        ({OLD_OWNER, OLD_READER}, 4),  # the rotation did not reach Postgres
        ({OWNER, OLD_READER}, 2),  # only one role was rotated
        ({OWNER, READER, OLD_READER}, 1),  # the retired password still works
        (set(), 2),
    ],
)
def test_the_roles_take_only_the_new_passwords(
    secrets: Path, valid: set[str], problems: int
) -> None:
    found = rotation_check.roles(
        secrets / "master.env.bak", secrets, lambda _role, password: password in valid
    )
    assert len(found) == problems
    assert not any(value in "".join(found) for value in (OWNER, READER, OLD_OWNER, OLD_READER))


def test_an_unreachable_postgres_is_not_a_refused_password(
    secrets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(**_: object) -> None:
        raise psycopg2.OperationalError("connection refused")

    monkeypatch.setattr(psycopg2, "connect", down)
    with pytest.raises(psycopg2.OperationalError):
        rotation_check.roles(secrets / "master.env.bak", secrets)


def test_the_script_fails_when_it_cannot_read_the_secrets(logs: Path) -> None:
    run = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), "scan", str(logs)], capture_output=True, check=False
    )
    assert run.returncode != 0


def steps() -> list[dict[str, str]]:
    job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["rotation-smoke"]
    return [step for step in job["steps"] if "run" in step]


def test_no_step_prints_a_log_or_the_output_of_a_catalog_command() -> None:
    for step in steps():
        script = step["run"].replace("\\\n", " ")
        for line in script.splitlines():
            if re.search(r"docker compose (logs|exec)", line):
                assert re.search(r'>"\$LOGS/[a-z-]+\.log" 2>&1$', line), line
            if re.search(r"\b(cat|tail|head|tee)\b", line) and "<<'SH'" not in line:
                assert step.get("if") == "failure()", line


def test_the_logs_are_shown_only_after_a_clean_scan() -> None:
    script = steps()[-1]["run"]
    assert steps()[-1]["if"] == "failure()"
    shown = script.index('tail -n +1 "$LOGS"')
    assert script.index("if sh /tmp/scan-logs.sh; then") < shown < script.index("else")


def test_every_stage_ends_with_a_scan_and_checks_the_retired_passwords() -> None:
    install, rotate, rollback = (step["run"] for step in steps()[1:4])
    for script in (install, rotate, rollback):
        assert script.rstrip().endswith("sh /tmp/scan-logs.sh")
    assert "check-roles.sh master.env.bak" in rotate
    assert "check-roles.sh master.env.rotated" in rollback
