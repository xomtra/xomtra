"""The code of a spike (spike/, ADR 137) reaches no image, add-on or release archive and
nothing of the product imports it."""

import ast
import re
import tomllib
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = ("packages", "services", "addon", "deploy", "testing", "scripts")
# Not those of the spike itself: ADR 137 allows it a local image that is never published.
DOCKERFILES = sorted(
    p
    for p in ROOT.rglob("Dockerfile*")
    if "node_modules" not in p.parts and p.relative_to(ROOT).parts[0] != "spike"
)
SPIKE = re.compile(r"(?<![\w-])\.?/?spike(?:/|\b)")
# The word alone also names a kind of anomaly in the product.
SPIKE_PATH = re.compile(r"(?<![\w-])spike(?:/|:/|\.[a-z])|(?:/|-m\s+)spike(?![\w-])")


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
        elif isinstance(node, ast.Call) and node.args:  # import_module("..."), __import__("...")
            function, first = ast.unparse(node.func), node.args[0]
            if function.endswith(("import_module", "__import__")) and isinstance(
                first, ast.Constant
            ):
                names.add(str(first.value).split(".")[0])
    return names


def takes_spike(pattern: str) -> bool:
    """A pattern of paths from the root (``.dockerignore``, workspace) can reach spike/."""
    return fnmatch("spike", pattern.removeprefix("./").strip("/").split("/")[0])


def archives(workflow: str) -> list[list[str]]:
    """The paths of every ``git archive <commit> <paths>``."""
    commands = re.findall(r"git archive([^\n>|;&]*)", workflow.replace("\\\n", " "))
    return [[w for w in c.split() if not w.startswith("-")][1:] for c in commands]


def test_the_build_context_leaves_the_spike_out() -> None:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    assert lines[0] == "**"  # everything is out unless listed
    assert not [x for x in lines if x.startswith("!") and takes_spike(x[1:])]
    # BuildKit takes <Dockerfile>.dockerignore instead of the one in the root.
    own = [p for p in ROOT.rglob("*.dockerignore") if "node_modules" not in p.parts]
    assert [p for p in own if p.relative_to(ROOT).parts[0] != "spike"] == [ROOT / ".dockerignore"]


@pytest.mark.parametrize("path", DOCKERFILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_dockerfile_takes_the_spike(path: Path) -> None:
    assert not SPIKE.search(path.read_text(encoding="utf-8"))


def test_no_workflow_but_its_own_touches_the_spike() -> None:
    for path in (ROOT / ".github/workflows").glob("*.y*ml"):
        text = path.read_text(encoding="utf-8")
        # The first tests it, the second asks a model about its synthetic data (ADR 166).
        if path.name in {"spike.yml", "llm-measurement.yml"}:  # neither may publish it
            flow = yaml.safe_load(text)
            scopes = [
                flow.get("permissions"),
                *(j.get("permissions") for j in flow["jobs"].values()),
            ]
            assert scopes[0] is not None, "without permissions the default of the repository counts"
            for scope in filter(None, scopes):
                assert isinstance(scope, dict)
                assert set(scope.values()) <= {"read", "none"}
        else:
            assert not SPIKE.search(text), path.name
        for paths in archives(text):
            assert paths, f"{path.name}: git archive without paths takes everything"
            assert not [p for p in paths if p.startswith((".", ":", "*")) or takes_spike(p)]


def test_the_workspace_leaves_the_spike_out() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert not [m for m in project["tool"]["uv"]["workspace"]["members"] if takes_spike(m)]


def test_no_file_of_the_product_names_a_path_of_the_spike() -> None:
    """Package settings, scripts of the services, mounts of Compose, ``python -m``."""
    skip = {"tests", "node_modules", ".venv", "__pycache__"}
    wrong = []
    for path in (p for top in PRODUCT for p in (ROOT / top).rglob("*")):
        if path.is_file() and not skip & set(path.relative_to(ROOT).parts):
            text = path.read_bytes().decode("utf-8", "replace")
            wrong += [str(path.relative_to(ROOT))] if SPIKE_PATH.search(text) else []
    assert wrong == []


def test_nothing_of_the_product_imports_the_spike() -> None:
    banned = spike_packages()
    sources = [p for top in PRODUCT for p in (ROOT / top).rglob("*.py")]
    assert len(sources) > 100
    # A script finds the modules next to it first: `evaluation` there is scripts/evaluation.py.
    scripts = ROOT / "scripts"
    beside = {p.stem for p in scripts.glob("*.py")}
    wrong = {
        str(p.relative_to(ROOT)): sorted(
            imports(p.read_text(encoding="utf-8"))
            & (banned - beside if p.parent == scripts else banned)
        )
        for p in sources
    }
    assert {k: v for k, v in wrong.items() if v} == {}


def test_the_checks_see_a_forbidden_case() -> None:
    assert "spike" in imports("def f():\n    from spike.commvault import client\n")
    assert "spike" in imports("import importlib as i\ni.import_module('spike.recon')\n")
    assert all(map(takes_spike, ("spike/**", "/spike", "s*/x", "**", "*")))
    assert archives("git archive --format=tar HEAD \\\n  > x") == [[]]
    for line in ("COPY spike /app", "COPY ./spike/commvault /app", "git archive HEAD spike"):
        assert SPIKE.search(line)
    assert not SPIKE.search("COPY services/mcp-server/spikes /app")
