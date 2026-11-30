"""The add-on option analysis_memory_budget (ADR 078): the Supervisor's schema, the
fallback of xomtra-env and the ingest settings accept the same sizes."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from hacore.analysis_window import parse_size_mib

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "addon/xomtra/rootfs/usr/local/bin/xomtra-analysis-budget"
_spec = importlib.util.spec_from_loader(
    "xomtra_analysis_budget", SourceFileLoader("xomtra_analysis_budget", str(SCRIPT))
)
assert _spec
assert _spec.loader
fallback = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fallback)


def schema_pattern() -> re.Pattern[str]:
    config = (REPO / "addon/xomtra/config.yaml").read_text(encoding="utf-8")
    m = re.search(r"^  analysis_memory_budget: match\((.+)\)\?$", config, re.MULTILINE)
    assert m, "the option is optional and matched by a pattern"
    return re.compile(m.group(1))


SIZES = ["1536MiB", "2G", "2GiB", "1,5 GiB", "512mib", "1.5GB", "128M", " 3GiB "]
NOT_SIZES = ["abc", "auto", "", "1.5.5G", "-1G", "2 X", "1536", "GiB", "2\nGiB"]
TOO_SMALL = ["100M", "127MiB", "0G", "64K"]


@pytest.mark.parametrize("value", SIZES)
def test_size_passes_the_schema_the_fallback_and_the_ingest(value: str) -> None:
    assert schema_pattern().match(value)
    assert fallback.budget(value) == value.strip()
    assert parse_size_mib(value) >= 128  # the worker starts with it


@pytest.mark.parametrize("value", NOT_SIZES)
def test_the_schema_refuses_what_is_not_a_size(value: str) -> None:
    """The Supervisor refuses to save it, so the add-on keeps its last options."""
    assert not schema_pattern().match(value)


@pytest.mark.parametrize("value", TOO_SMALL)
def test_too_small_falls_back_to_auto(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    """It passes the schema, but the worker would refuse it: auto and a log line."""
    assert schema_pattern().match(value)
    with pytest.raises(ValueError, match="below 128 MiB"):
        parse_size_mib(value)
    assert fallback.budget(value) == "auto"
    assert "using auto" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "auto", "AUTO", "abc", "2\nGiB"])
def test_empty_auto_and_garbage_print_auto(value: str) -> None:
    assert fallback.budget(value) == "auto"


def test_script_prints_the_budget() -> None:
    out = subprocess.run(  # noqa: S603 - the script of this tree
        [sys.executable, str(SCRIPT), "1536MiB"], capture_output=True, text=True, check=True
    )
    assert out.stdout == "1536MiB\n"
    out = subprocess.run(  # noqa: S603 - the script of this tree
        [sys.executable, str(SCRIPT), "100M"], capture_output=True, text=True, check=True
    )
    assert out.stdout == "auto\n"
    assert "using auto" in out.stderr
