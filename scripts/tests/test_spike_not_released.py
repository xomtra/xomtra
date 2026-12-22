"""The code of a spike (spike/, ADR 137) reaches no image, add-on or release archive and
nothing of the product imports it."""

import ast
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = ("packages", "services", "addon", "deploy", "testing", "scripts")
DOCKERFILES = sorted(p for p in ROOT.rglob("Dockerfile*") if "node_modules" not in p.parts)
SPIKE = re.compile(r"(?<![\w-])\.?/?spike(?:/|\b)")


def spike_packages() -> set[str]:
    """Import names under spike/: every folder and module, and the name itself."""
    found = {p.stem for p in (ROOT / "spike").rglob("*.py")} | {
        p.parent.name for p in (ROOT / "spike").rglob("*.py")
    }
    generic = {"__init__", "__main__", "conftest", "src", "tests"}
    return {n for n in found if n not in generic and not n.startswith("test_")} | {"spike"}


def imports(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    return names


def test_the_build_context_leaves_the_spike_out() -> None:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    assert lines[0] == "**"  # everything is out unless listed
    assert not [x for x in lines if x.startswith("!") and ("spike" in x or x in ("!**", "!*"))]


@pytest.mark.parametrize("path", DOCKERFILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_dockerfile_takes_the_spike(path: Path) -> None:
    assert not SPIKE.search(path.read_text(encoding="utf-8"))


def test_the_release_and_the_workspace_leave_the_spike_out() -> None:
    for name in ("release.yml", "promote.yml"):
        assert not SPIKE.search((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert not [m for m in project["tool"]["uv"]["workspace"]["members"] if "spike" in m]


def test_nothing_of_the_product_imports_the_spike() -> None:
    banned = spike_packages()
    sources = [p for top in PRODUCT for p in (ROOT / top).rglob("*.py")]
    assert len(sources) > 100
    wrong = {
        str(p.relative_to(ROOT)): sorted(imports(p.read_text(encoding="utf-8")) & banned)
        for p in sources
    }
    assert {k: v for k, v in wrong.items() if v} == {}


def test_the_checks_see_a_forbidden_case() -> None:
    assert "spike" in imports("def f():\n    from spike.commvault import client\n")
    for line in ("COPY spike /app", "COPY ./spike/commvault /app", "git archive HEAD spike"):
        assert SPIKE.search(line)
    assert not SPIKE.search("COPY services/mcp-server/spikes /app")
