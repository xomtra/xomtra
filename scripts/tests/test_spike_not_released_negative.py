"""Independent negative tests of ``test_spike_not_released.py`` (ADR 137 C, ADR 139 C1).

Written by another session than that file (ADR 104 point 3). ADR 137: CI has a test that
fails once code of ``spike/`` gets into an image or the product imports it. Here a copy of
the repository gets such a change and the checks must fail on it.

Gaps are ``xfail(strict=True)`` with the finding ID ``N338-n`` (ADR 120 point 4).
"""

import importlib.util
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECKS = "scripts/tests/test_spike_not_released.py"


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    """The tracked files, with a spike as ADR 137 lays it out."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    for name in filter(None, listed.stdout.split("\0")):
        top = name.split("/")[0]
        if top not in ("docs", "changelog.d") and (ROOT / name).is_file():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, tmp_path / name)
    for package in ("commvault", "rdbms", "recon"):
        write(tmp_path, f"spike/{package}/__init__.py", "")
        write(tmp_path, f"spike/{package}/pull_reports.py", "import hacore\n")
    return tmp_path


def write(root: Path, name: str, text: str) -> None:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text, encoding="utf-8")


def replace(root: Path, name: str, old: str, new: str) -> None:
    text = (root / name).read_text(encoding="utf-8")
    assert old in text
    write(root, name, text.replace(old, new, 1))


def failed(root: Path) -> list[str]:
    """The checks of the copy that fail; the module takes its root from its own place."""
    spec = importlib.util.spec_from_file_location("planted_checks", root / CHECKS)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    wrong = []
    for name in [n for n in vars(module) if n.startswith("test_")]:
        check: Callable[..., None] = getattr(module, name)
        calls = [(p,) for p in module.DOCKERFILES] if "dockerfile" in name else [()]
        for arguments in calls:
            try:
                check(*arguments)
            except AssertionError:
                wrong.append(name)
    return wrong


def test_control_a_spike_on_its_own_passes(copy: Path) -> None:
    assert failed(copy) == []


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        (".dockerignore", "!uv.lock", "!uv.lock\n!spike/**"),
        (".dockerignore", "!uv.lock", "!uv.lock\n!spike/commvault"),
        (".dockerignore", "**\n", ""),
        ("services/ingest/Dockerfile", "\nFROM ", "\nCOPY spike/rdbms /app/rdbms\nFROM "),
        ("addon/xomtra/Dockerfile", "\nFROM ", "\nADD ./spike /opt\nFROM "),
        (".github/workflows/release.yml", "HEAD deploy/compose", "HEAD spike deploy/compose"),
        ("pyproject.toml", '"services/*"', '"services/*", "spike/*"'),
    ],
)
def test_a_direct_way_into_the_release_is_caught(copy: Path, name: str, old: str, new: str) -> None:
    replace(copy, name, old, new)
    assert failed(copy)


@pytest.mark.parametrize(
    "line",
    [
        "import spike",
        "import spike.recon as r",
        "from spike import commvault",
        "from commvault.pull_reports import x",
        "import os, rdbms",
        "def f():\n    try:\n        from recon import y\n    except ImportError:\n        pass",
        "if False:\n    import pull_reports",
    ],
)
def test_every_form_of_an_import_is_caught(copy: Path, line: str) -> None:
    write(copy, "packages/hacore/src/hacore/planted.py", line + "\n")
    assert failed(copy)


def test_only_a_script_beside_a_module_of_the_same_name_may_import_it(copy: Path) -> None:
    write(copy, "spike/twin/answers.py", "x = 1\n")
    write(copy, "scripts/twin.py", "x = 1\n")
    write(copy, "scripts/uses_twin.py", "import twin\n")
    assert failed(copy) == []
    for name in ("services/planted.py", "packages/planted.py", "scripts/ci/planted.py"):
        write(copy, name, "import twin\n")
        assert failed(copy) == ["test_nothing_of_the_product_imports_the_spike"], name
        (copy / name).unlink()


@pytest.mark.parametrize("top", ["services/ingest", "services/mcp-server/src", "scripts"])
def test_an_import_in_every_part_of_the_product_is_caught(copy: Path, top: str) -> None:
    write(copy, f"{top}/planted.py", "import spike\n")
    assert failed(copy)


def plant_wildcard(root: Path) -> None:
    replace(root, ".dockerignore", "!uv.lock", "!uv.lock\n!s*/**")


def plant_own_ignore_file(root: Path) -> None:
    # BuildKit takes <Dockerfile>.dockerignore instead of the one in the root.
    write(root, "services/ingest/Dockerfile.dockerignore", "docs\n")
    replace(root, "services/ingest/Dockerfile", "\nFROM ", "\nCOPY . /src\nFROM ")


def plant_member_pattern(root: Path) -> None:
    replace(root, "pyproject.toml", '"services/*"', '"services/*", "s*/commvault"')


def plant_forced_include(root: Path) -> None:
    path = "packages/hacore/pyproject.toml"
    text = (root / path).read_text(encoding="utf-8")
    table = '\n[tool.hatch.build.targets.wheel.force-include]\n"../../spike/recon" = "recon"\n'
    write(root, path, text + table)


def plant_whole_archive(root: Path) -> None:
    name = ".github/workflows/release.yml"
    replace(root, name, "HEAD deploy/compose LICENSE NOTICE", "HEAD")


def plant_dynamic_import(root: Path) -> None:
    code = 'import importlib\n\nm = importlib.import_module("spike.commvault")\n'
    write(root, "packages/hacore/src/hacore/planted.py", code)


def plant_service_script(root: Path) -> None:
    run = "addon/xomtra/rootfs/etc/s6-overlay/s6-rc.d/worker/run"
    text = (root / run).read_text(encoding="utf-8")
    write(root, run, text + "python -m spike.commvault\n")


def plant_compose_mount(root: Path) -> None:
    mount = "- ./postgres/ensure-databases.sh:/ensure-databases.sh:ro"
    replace(root, "deploy/compose/compose.yaml", mount, f"{mount}\n      - ../../spike:/spike:ro")


def plant_published_image(root: Path) -> None:
    entry = "- image: xomtra-spike\n            context: spike\n            file: spike/Dockerfile"
    old = "- image: xomtra-mcp\n"
    replace(root, ".github/workflows/ci.yml", old, f"{entry}\n          {old}")


# N338-8 (medium), fixed in 0b78acf.
@pytest.mark.parametrize(
    "plant",
    [
        plant_wildcard,
        plant_own_ignore_file,
        plant_member_pattern,
        plant_forced_include,
        plant_whole_archive,
        plant_dynamic_import,
        plant_service_script,
        plant_compose_mount,
        plant_published_image,
    ],
    ids=lambda f: f.__name__.removeprefix("plant_"),
)
def test_an_indirect_way_into_the_release_is_caught(
    copy: Path, plant: Callable[[Path], None]
) -> None:
    plant(copy)
    assert failed(copy)


def plant_long_mount(root: Path) -> None:
    mount = "- ./postgres/ensure-databases.sh:/ensure-databases.sh:ro"
    long = "- type: bind\n        source: ../../spike\n        target: /x"
    replace(root, "deploy/compose/compose.yaml", mount, f"{mount}\n      {long}")


def plant_compose_build(root: Path) -> None:
    service = "services:\n  planted:\n    build: ../../spike\n"
    replace(root, "deploy/compose/compose.yaml", "services:\n", service)


def plant_forced_folder(root: Path) -> None:
    path = "packages/hacore/pyproject.toml"
    table = '\n[tool.hatch.build.targets.wheel.force-include]\n"../../spike" = "extra"\n'
    write(root, path, (root / path).read_text(encoding="utf-8") + table)


def plant_module_run(root: Path) -> None:
    run = "addon/xomtra/rootfs/etc/s6-overlay/s6-rc.d/worker/run"
    write(root, run, (root / run).read_text(encoding="utf-8") + "python -m spike\n")


def plant_workflow_write_all(root: Path) -> None:
    write(root, ".github/workflows/spike.yml", "on: push\npermissions: write-all\njobs: {}\n")


def plant_workflow_quoted(root: Path) -> None:
    text = 'on: push\npermissions: {"packages": "write"}\njobs: {}\n'
    write(root, ".github/workflows/spike.yml", text)


# N338-10 (medium), fixed in 35c19dc.
@pytest.mark.parametrize(
    "plant",
    [
        plant_long_mount,
        plant_compose_build,
        plant_forced_folder,
        plant_module_run,
        plant_workflow_write_all,
        plant_workflow_quoted,
    ],
    ids=lambda f: f.__name__.removeprefix("plant_"),
)
def test_the_whole_folder_and_a_publishing_workflow_are_caught(
    copy: Path, plant: Callable[[Path], None]
) -> None:
    plant(copy)
    assert failed(copy)


def test_control_a_local_image_and_a_reading_workflow_of_the_spike_pass(copy: Path) -> None:
    write(copy, "spike/Dockerfile", "FROM scratch\nCOPY spike /spike\n")
    text = "on: push\npermissions:\n  contents: read\njobs: {}\n"
    write(copy, ".github/workflows/spike.yml", text)
    assert failed(copy) == []
