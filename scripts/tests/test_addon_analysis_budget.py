"""The add-on option analysis_memory_budget (ADR 078): the Supervisor's schema, the
fallback in xomtra-env and the ingest settings agree on sizes."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from hacore.analysis_window import parse_size_mib

REPO = Path(__file__).resolve().parents[2]
ENV = REPO / "addon/xomtra/rootfs/usr/local/bin/xomtra-env"


def schema_pattern() -> re.Pattern[str]:
    config = (REPO / "addon/xomtra/config.yaml").read_text(encoding="utf-8")
    m = re.search(r"^  analysis_memory_budget: match\((.+)\)\?$", config, re.MULTILINE)
    assert m, "the option is optional and matched by a pattern"
    return re.compile(m.group(1))


def fallback(value: str) -> subprocess.CompletedProcess[str]:
    """The function budget() of xomtra-env, run by sh as the services run it."""
    text = ENV.read_text(encoding="utf-8")
    m = re.search(r"^budget\(\) \{.*?^\}\n", text, re.MULTILINE | re.DOTALL)
    assert m, "xomtra-env defines budget()"
    sh = shutil.which("sh")
    assert sh
    return subprocess.run(  # noqa: S603 - the shell function of this tree
        [sh, "-c", f'{m.group(0)}budget "$1"', "sh", value],
        capture_output=True,
        text=True,
        check=True,
    )


def test_xomtra_env_passes_the_option_through_the_fallback() -> None:
    text = ENV.read_text(encoding="utf-8")
    assert re.search(
        r'^XOMTRA_ANALYSIS_MEMORY_BUDGET=\$\(budget "\$\(opt analysis_memory_budget auto\)"\)$',
        text,
        re.MULTILINE,
    )


SIZES = ["1536MiB", "2G", "2GiB", "2gib", "2Gb", "1,5 GiB", "512mib", "1.5GB", "128M", "1T"]
SIZES += ["262144K", " 3GiB "]
NOT_SIZES = ["abc", "auto", "", "1.5.5G", "-1G", "2 X", "1536", "GiB", "2\nGiB"]
TOO_SMALL = ["100M", "127MiB", "0G", "64K"]


@pytest.mark.parametrize("value", SIZES)
def test_size_passes_the_schema_the_fallback_and_the_ingest(value: str) -> None:
    assert schema_pattern().match(value)
    assert fallback(value).stdout == value.strip() + "\n"
    assert parse_size_mib(value) >= 128  # the worker starts with it


@pytest.mark.parametrize("value", NOT_SIZES)
def test_the_schema_refuses_what_is_not_a_size(value: str) -> None:
    """The Supervisor refuses to save it, so the add-on keeps its last options."""
    assert not schema_pattern().match(value)


@pytest.mark.parametrize("value", TOO_SMALL)
def test_too_small_falls_back_to_auto(value: str) -> None:
    """It passes the schema, but the worker would refuse it: auto and a log line."""
    assert schema_pattern().match(value)
    with pytest.raises(ValueError, match="below 128 MiB"):
        parse_size_mib(value)
    out = fallback(value)
    assert out.stdout == "auto\n"
    assert "using auto" in out.stderr


@pytest.mark.parametrize("value", ["", "auto", "AUTO", "abc", "2\nGiB"])
def test_empty_auto_and_garbage_print_auto(value: str) -> None:
    assert fallback(value).stdout == "auto\n"
