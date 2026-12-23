"""The check of the published images (ADR 144 point 3): the list matches the code, and an
item that is not on it fails. The file system of an image is given as a dict; the finished
images themselves are examined in ci.yml."""

import importlib.util
import json
import py_compile
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SITE = "app/.venv/lib/python3.13/site-packages"
_spec = importlib.util.spec_from_file_location(
    "release_contents", ROOT / "scripts/ci/release_contents.py"
)
assert _spec
assert _spec.loader
contents = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(contents)

LOCK = (ROOT / "uv.lock").read_text(encoding="utf-8")
LISTED = tomllib.loads(contents.LIST.read_text(encoding="utf-8"))
SOURCES = {
    "hacore": "packages/hacore/src",
    "xomtra-mcp": "services/mcp-server/src",
    "xomtra-ingest": "services/ingest/src",
}
type Image = dict[str, bytes]


def install(image: Image, name: str, files: dict[str, bytes], requires: Iterable[str] = ()) -> None:
    info = f"{name.replace('-', '_')}-1.0.dist-info"
    image |= {f"{SITE}/{path}": data for path, data in files.items()}
    needs = "".join(f"Requires-Dist: {r}>=1\n" for r in requires)
    image[f"{SITE}/{info}/METADATA"] = f"Name: {name}\n{needs}".encode()
    rows = [*files, f"{info}/METADATA", f"{info}/RECORD"]
    image[f"{SITE}/{info}/RECORD"] = "".join(f"{r},,\n" for r in rows).encode()


@pytest.fixture
def image() -> Image:
    """The add-on: the three packages as they are in the repository, and a library."""
    paths = LISTED["images"]["xomtra-addon"]["loose"]
    named = (p.removeprefix("/").replace("[0-9]", "1").replace("*", "x") for p in paths)
    built: Image = dict.fromkeys(named, b"")
    for name, folder in SOURCES.items():
        top = ROOT / folder
        project = tomllib.loads((top.parent / "pyproject.toml").read_text(encoding="utf-8"))
        needs = [re.split("[<>=]", d)[0] for d in project["project"]["dependencies"]]
        files = (p for p in top.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        install(built, name, {p.relative_to(top).as_posix(): p.read_bytes() for p in files}, needs)
    install(built, "numpy", {"numpy/__init__.py": b"import subprocess\n"})
    return built


def served() -> dict[str, list[str]]:
    return {kind: list(names) for kind, names in LISTED["mcp"].items()}


def differences(image: Image, answer: dict[str, list[str]] | None = None) -> list[str]:
    wrong, found = contents.scan(image, image.__getitem__, LOCK)
    return [*wrong, *contents.check("xomtra-addon", found, answer or served(), LISTED)]


def test_the_list_matches_the_code(image: Image) -> None:
    assert differences(image) == []


def add(path: str, text: str) -> Callable[[Image], None]:
    """A new module of a listed package, in its RECORD like after an installation."""

    def plant(image: Image) -> None:
        image[f"{SITE}/{path}"] = text.encode()
        record = f"{SITE}/{path.split('/', maxsplit=1)[0]}-1.0.dist-info/RECORD"
        image[record] += f"{path},,\n".encode()

    return plant


def package(name: str, text: str = "") -> Callable[[Image], None]:
    return lambda image: install(image, name, {f"{name}/__init__.py": text.encode()})


def loose(path: str, text: str = "") -> Callable[[Image], None]:
    return lambda image: image.update({path: text.encode()})


TOOL = """
def register(mcp):
    if False:
        @mcp.tool(annotations=1)
        def restore(): ...
"""


@pytest.mark.parametrize(
    ("plant", "message"),
    [
        (package("commvault"), "forbidden in a release"),
        (package("cvpysdk"), "forbidden in a release"),
        (package("rdbms"), "forbidden in a release"),
        (add("hacore/sources/rdbms.py", "ENABLED = False\n"), "forbidden in a release"),
        (add("hacore/more.py", 'SOURCE = "rdbms"\n'), "more.py: names what is forbidden"),
        (loose("etc/more", "source: RDBMS\n"), "/etc/more: names what is forbidden"),
        (add("hacore/sources/commvault.py", "ENABLED = False\n"), "forbidden in a release"),
        (add("hacore/backup.py", "NAME = 'CommVault'\n"), "names what is forbidden"),
        (loose("etc/s6-overlay/run", "python -m x --source commvault\n"), "names what is"),
        (loose("opt/commvault/client.js"), "forbidden in a release"),
        (package("backups"), "package: backups is not on the list"),
        (add("hacore/cmdb.py", "import pyodbc\n"), "libraries: pyodbc is not"),
        (add("hacore/cmdb.py", "from urllib import request\n"), "hacore.cmdb: urllib.request"),
        (add("hacore/cmdb.py", "def f():\n    import httpx\n"), "hacore.cmdb: httpx is not"),
        (add("hacore/cmdb.py", "import importlib as i\ni.import_module(x)"), "<computed>"),
        (
            add("hacore/cmdb.py", 'T = "jobs"\ns = f"CREATE TABLE {a}.{T} (x INT)"'),
            "tables: jobs is not",
        ),
        (
            add("hacore/cmdb.py", 's = f"CREATE TABLE {a}.{T} (x INT)"'),
            "tables: hacore.cmdb: {T} is not",
        ),
        (add("hacore/cmdb.py", 's = "create table if not exists l.b.assets(x INT)"'), "assets is"),
        (add("xomtra_mcp/more.py", TOOL), "tool in the code: restore is not"),
        (add("xomtra_mcp/more.py", "mcp.add_tool(f)\n"), "xomtra_mcp.more: add_tool is not"),
        (add("xomtra_mcp/more.py", "mcp.mount(other)\n"), "xomtra_mcp.more: mount is not"),
        (add("xomtra_mcp/more.py", "@mcp.prompt\ndef p(): ..."), "xomtra_mcp.more: prompt is not"),
        (add("hacore/more.py", TOOL), "hacore, MCP tool in the code: restore is not"),
        (add("xomtra_mcp/more.py", "reg = mcp.tool\n"), "xomtra_mcp.more: tool is not"),
        (add("hacore/more.py", ""), "hacore, files: hacore/more.py is not"),
        (add("hacore/m/9.sql", "CREATE TABLE a.jobs (x INT)"), "tables: jobs is not"),
        (add("hacore/m/9.sql", "SELECT * FROM 'https://x.example/a'"), "SQL https is not"),
        (add("hacore/m/9.sql", "MODEL (name silver.jobs)"), "tables: jobs is not"),
        (loose("usr/local/bin/sync"), "loose file: /usr/local/bin/sync is not"),
        (loose("usr/share/x", "comm-vault"), "/usr/share/x: names what is"),
        (loose(f"{SITE}/backups/__init__.py"), "loose file: /app"),
        (loose(f"{SITE}/x.pth", "import x"), "x.pth is not on the list"),
        (loose("usr/local/lib/python3.13/sitecustomize.py"), "sitecustomize.py is not"),
        (loose("usr/local/lib/python3.13/lib-dynload/sync.cpython-313.so"), "sync.cpython"),
        (loose("usr/local/bin/python-sync"), "python-sync is not"),
        (loose("usr/local/lib/python3.13/json.sh"), "json.sh is not"),
        (loose("usr/local/lib/python3.13/json.sync.py"), "json.sync.py is not"),
        (loose("usr/local/lib/python3.13/lib-dynload/_ssl.sync.so"), "_ssl.sync.so is not"),
        (loose("app/duckdb_extensions/v1/x/y/httpfs.duckdb_extension"), "x/y/httpfs"),
        (loose("app/duckdb_extensions/v1/x/httpfs.duckdb_extension.py"), "extension.py"),
        (add("hacore/m/9.sql", "install httpfs"), "SQL install is not"),
        (add("hacore/cmdb.py", "from http.server import HTTPServer"), "http.server is not"),
        (add("hacore/cmdb.py", "x = asyncio.start_server(f)"), "start_server is not"),
        (add("hacore/cmdb.py", "from os import system"), "hacore.cmdb: os.system is not"),
        (add("hacore/cmdb.py", "from logging import handlers"), "logging.handlers is not"),
        (add("hacore/cmdb.py", "import logging.handlers as h"), "logging.handlers is not"),
        (add("hacore/cmdb.py", "from xmlrpc import server"), "xmlrpc.server is not"),
        (add("hacore/cmdb.py", "import os as o\no.system(x)"), "hacore.cmdb: system is not"),
        (add("hacore/cmdb.py", "logging.handlers.HTTPHandler(x)"), "HTTPHandler is not"),
        (add("hacore/cmdb.py", "loop.subprocess_exec(f, x)"), "subprocess_exec is not"),
        (loose("usr/local/lib/python3.13/lib-dynload/xxsync.so"), "xxsync.so is not"),
        (add("hacore/m/9.sql", "COPY t TO 's3://x/a'"), "SQL s3 is not"),
        (loose("etc/sync", "#!/bin/sh"), "/etc/sync is not"),
        (loose("var/cache/x/sync.pyc"), "sync.pyc is not"),
        (loose("usr/share/man/man1/sync", "\x7fELF"), "man1/sync is not"),
        (add("hacore/cmdb.py", "s = \"attach 'gcs://x/a' as a\""), "SQL attach is not"),
        (add("hacore/cmdb.py", "import os\nos.execvp(x, y)"), "execvp is not"),
        (loose("opt/x/run.py"), "loose file: /opt/x/run.py is not"),
        (loose("opt/x/__pycache__/run.cpython-313.pyc"), "loose file: /opt/x/__pycache__"),
    ],
)
def test_an_unknown_item_fails(image: Image, plant: Callable[[Image], None], message: str) -> None:
    plant(image)
    assert [line for line in differences(image) if message in line]


def test_a_compiled_file_is_what_its_source_compiles_to(image: Image, tmp_path: Path) -> None:
    folder = f"{SITE}/hacore"
    for name in ("__init__", "missing"):
        image[f"{folder}/__pycache__/{name}.cpython-313.pyc"] = b""
    _, found = contents.scan(image, image.__getitem__, LOCK)
    beside = (f"/{folder}/__pycache__/__init__.cpython-313.pyc", f"/{folder}/__init__.py")
    assert contents.compiled(image, found) == [beside]
    assert any("missing.cpython-313.pyc is not" in line for line in differences(image))

    source, other = tmp_path / "a.py", tmp_path / "b.py"
    source.write_text("def f():\n    assert x\n", encoding="utf-8")
    other.write_text("def f():\n    assert y\n", encoding="utf-8")
    pairs = []
    for name, text, level in (("a", source, 0), ("a.opt-1", source, 1), ("b", other, 0)):
        path = str(tmp_path / f"{name}.pyc")
        py_compile.compile(str(text), cfile=path, optimize=level)
        pairs.append((path, str(source)))
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-S", "-c", contents.BYTECODE],
        input=json.dumps(pairs),
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout == f"BYTECODE {json.dumps([str(tmp_path / 'b.pyc')])}\n"


def test_the_limits_the_docs_name(image: Image) -> None:
    """Kept on purpose (docs/releasing.md); a change here needs a change there."""
    image[f"{SITE}/other-1.0.dist-info/METADATA"] = b"Name: httpx2"
    image[f"{SITE}/other-1.0.dist-info/RECORD"] = b"httpx2/more.py,,\n"
    image[f"{SITE}/httpx2/more.py"] = image["usr/bin/tar"] = b"import socket"
    image["var/lib/dpkg/info/tar.list"] = b"/usr/bin/tar\n"
    image["usr/local/lib/python3.13/json/more.py"] = b"import socket"
    image["etc/more.conf"] = b"x = 1"
    assert not [line for line in differences(image) if "more" in line or "tar" in line]


def test_libraries_and_the_distribution_may_use_the_word_rdbms(image: Image) -> None:
    install(image, "httpx2", {"httpx2/more.py": b"# any RDBMS"})
    image["var/lib/dpkg/status"] = b"an RDBMS"
    assert differences(image) == []
    image["usr/bin/tar"] = b"any RDBMS"
    image["var/lib/dpkg/info/tar.list"] = b"/usr/bin/tar\n"
    assert differences(image) == ["/usr/bin/tar: names what is forbidden"]


def test_only_files_of_the_distribution_are_listed_for_the_word() -> None:
    """A file of ours on this list could name the connector unseen."""
    loose = {path for image in LISTED["images"].values() for path in image["loose"]}
    assert set(LISTED) == {"images", "mcp", "packages", "rdbms"}
    for path in LISTED["rdbms"]["files"]:
        assert re.match(r"/(etc/init\.d|usr/lib/systemd/system|usr/share/doc|var/lib/dpkg)/", path)
        assert not any(contents.matches(path, pattern) for pattern in loose)


def test_a_command_of_a_package_of_ours_is_listed(image: Image) -> None:
    image["app/.venv/bin/sync"] = b"#!python"
    image[f"{SITE}/hacore-1.0.dist-info/RECORD"] += b"../../../bin/sync,,\n"
    assert differences(image) == ["loose file: /app/.venv/bin/sync is not on the list"]


def test_the_forbidden_name_is_found_in_wide_characters(image: Image) -> None:
    for encoding in ("utf-16", "utf-32"):
        image["etc/x"] = "commvault".encode(encoding)
        assert differences(image) == ["/etc/x: names what is forbidden"]


def test_files_of_the_distribution_are_no_loose_files(image: Image) -> None:
    image["usr/bin/tar"] = image["usr/lib/apt/x"] = image["sbin/apk"] = b""
    assert len(differences(image)) == 3
    image["var/lib/dpkg/info/tar.list"] = b"/.\n/bin\n/bin/tar\n/usr/lib/apt/x\n"
    image["lib/apk/db/installed"] = b"P:apk\nF:sbin\nR:apk\n"
    assert differences(image) == []


def test_what_python_and_the_system_bring_is_no_loose_file(image: Image) -> None:
    lib = "usr/local/lib/python3.13"
    for path in (
        f"{lib}/json/__init__.py",
        f"{lib}/__pycache__/ast.cpython-313.pyc",
        f"{lib}/lib-dynload/_ssl.cpython-313-x86_64-linux-gnu.so",
        "usr/local/bin/python3.13",
        "var/lib/dpkg/info/tar.postinst",
    ):
        image[path] = b"#!"
    image["etc/hostname"] = b"x"
    image["usr/bin/wc"] = b"/bin/busybox"  # the target of a link
    assert differences(image) == []
    image["usr/bin/wc"] = b"/opt/x"
    image["opt/wc"] = b"/bin/busybox"
    assert len(differences(image)) == 2


@pytest.mark.parametrize("kind", ["tools", "resources", "resource_templates", "prompts"])
def test_an_unknown_item_of_the_running_server_fails(image: Image, kind: str) -> None:
    answer = served()
    answer[kind].append("restore")
    assert differences(image, answer) == [f"MCP server, {kind}: restore is not on the list"]


def test_an_item_that_is_only_on_the_list_fails(image: Image) -> None:
    answer = served()
    answer["tools"].remove("get_brief")
    assert differences(image, answer) == [
        "MCP server, tools: get_brief is on the list and not in the image"
    ]
    for path in [p for p in image if "xomtra_ingest" in p]:
        del image[path]
    assert "package: xomtra-ingest is on the list and not in the image" in differences(image)


def test_what_cannot_be_read_fails(image: Image) -> None:
    _, found = contents.scan(image, image.__getitem__, LOCK)
    assert contents.check("xomtra-new", found, served(), LISTED)  # an image without a list
    assert contents.check("xomtra-addon", found, None, LISTED)  # the server was not asked
    add("hacore/broken.py", "def (\n")(image)
    with pytest.raises(SyntaxError):
        differences(image)
    del image[f"{SITE}/hacore-1.0.dist-info/RECORD"]
    with pytest.raises(contents.UnreadableError):
        differences(image)


def test_ci_examines_every_published_image() -> None:
    """Before the merge in jobs of required checks, and each digest before it is signed."""
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    runs: dict[str, list[str]] = {}
    for job in ("build", "upgrade-addon", "publish"):
        steps = ci["jobs"][job]["steps"]
        runs[job] = [s.get("run", "") for s in steps]
        mine = [s for s in steps if "release_contents.py" in s.get("run", "")]
        assert len(mine) == 1
        assert not {"if", "continue-on-error"} & set(mine[0])
        assert "||" not in mine[0]["run"]
    published = {i["image"] for i in ci["jobs"]["publish"]["strategy"]["matrix"]["include"]}
    assert {re.sub(r"-(amd64|aarch64)$", "", i) for i in published} == set(LISTED["images"])
    before = "\n".join(runs["build"] + runs["upgrade-addon"])
    for image in LISTED["images"]:
        assert re.search(rf"release_contents\.py[^;&|]* {image} {image}:ci\b", before)
    steps = ci["jobs"]["publish"]["steps"]
    order = [
        next(i for i, step in enumerate(steps) if word in str(step))
        for word in (
            "push-by-digest=true",
            "release_contents.py",
            "cosign sign",
            "imagetools create",
        )
    ]
    assert order == sorted(order)
    assert "main" not in str(steps[order[0]]["with"]["tags"])


def test_the_list_belongs_to_the_maintainer() -> None:
    owners = (ROOT / ".github/CODEOWNERS").read_text(encoding="utf-8").splitlines()
    assert "/scripts/ci/release_contents.toml @xomtra-admin" in owners
