#!/usr/bin/env python3
"""What a published image contains, compared with the maintainer's list (ADR 144 point 3).

    python3 scripts/ci/release_contents.py xomtra-mcp <image reference>

Until Gate β no image contains the package ``commvault``, not even turned off, and its data
sources and MCP tools are exactly those of ``release_contents.toml``. An item that is not on
the list fails, an item of the list that is missing too, and so does everything that cannot
be read. The finished image is examined, not the repository: its file system from
``docker export``, and the tools the MCP server in it registers.

A data source shows as a package, a library, a module with a network or database client or
a table of the lake. Standard library only.
"""

from __future__ import annotations

import ast
import csv
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
LIST = Path(__file__).with_suffix(".toml")
PYPI = "https://pypi.org/simple"
# cvpysdk is the vendor's own library.
FORBIDDEN = re.compile(r"commvault|cvpysdk", re.IGNORECASE)
# Imports that can bring data in; any other library outside the standard one is listed by name.
CLIENTS = frozenset(
    """
    socket http.client urllib.request ftplib imaplib poplib smtplib xmlrpc.client sqlite3
    subprocess httpx httpx2 requests urllib3 aiohttp websockets psycopg psycopg2 asyncpg
    pyodbc pymssql sqlalchemy
    """.split()  # noqa: SIM905 - one word per name reads better
)
PACKAGES_DIR = re.compile(r"^(.*/(?:site|dist)-packages)/(.+)$")
# Python itself and what the packages of Debian bring.
SYSTEM = re.compile(r"usr/(?:local/lib/python3\.\d+|lib|share)/")
CODE = (".py", ".pyc", ".pyz", ".pth", ".egg", ".whl", ".zip")
REGISTRATIONS = frozenset(
    """
    tool resource prompt add_tool add_resource add_template add_resource_template add_prompt
    add_provider mount import_server from_function from_openapi from_fastapi as_proxy
    create_proxy
    """.split()  # noqa: SIM905 - one word per name reads better
)
CREATE_TABLE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?!IF\s)([^\s(]+)",
    re.IGNORECASE,
)
# Runs in the image: what the server registers when it has data. The guard is left out, it
# would hide tools by role.
PROBE = """
import asyncio, json
from xomtra_mcp.config import Settings
from xomtra_mcp.server import create_server
async def main():
    server = create_server(Settings(auth_mode="none", host="127.0.0.1"), data=object())
    found = {}
    for kind in ("tools", "resources", "resource_templates", "prompts"):
        items = await getattr(server, "list_" + kind)(run_middleware=False)
        found[kind] = [str(getattr(i, "uri", None) or i.name) for i in items]
    print("CONTENTS " + json.dumps(found))
asyncio.run(main())
"""
type Items = dict[str, set[str]]


class UnreadableError(Exception):
    """The image cannot be examined; the check fails."""


def normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def third_party(lock: str) -> set[str]:
    """The packages uv.lock takes from PyPI; every other one in an image is our own."""
    packages = tomllib.loads(lock)["package"]
    return {normal(p["name"]) for p in packages if p["source"].get("registry") == PYPI}


def constant_names(tree: ast.Module) -> dict[str, str]:
    """``NAME = "text"`` of a module."""
    return {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def tables(tree: ast.Module) -> set[str]:
    """The tables a module creates, temporary ones aside. A name that is not a constant of
    the module stays as the expression, so it is not on the list."""
    known = constant_names(tree)
    found = set()
    inside = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = ""
            for part in node.values:
                if isinstance(part, ast.Constant):
                    text += str(part.value)
                elif isinstance(part, ast.FormattedValue):
                    source = ast.unparse(part.value)
                    if isinstance(part.value, ast.Call) and part.value.args:  # table(NAME, alias)
                        first = ast.unparse(part.value.args[0])
                        source = first if first in known else ast.unparse(part.value.func)
                    text += known.get(source, "{" + re.sub(r"[\s(]", "", source) + "}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = "" if id(node) in inside else node.value
        else:
            continue
        found |= {m.rsplit(".", 1)[-1].strip('"') for m in CREATE_TABLE.findall(text)}
    return found


def imports(tree: ast.Module) -> set[str]:
    """Every absolute import; an import by a computed name is ``<computed>``."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found |= {f"{node.module}.{alias.name}" for alias in node.names}
        elif isinstance(node, ast.Call):
            function = ast.unparse(node.func).rsplit(".", 1)[-1]
            if function in ("import_module", "__import__"):
                first = node.args[0] if node.args else None
                plain = isinstance(first, ast.Constant) and isinstance(first.value, str)
                found.add(first.value if plain else "<computed>")  # type: ignore[union-attr]
    return found


def registrations(tree: ast.Module, module: str) -> set[str]:
    """MCP tools by their decorator, also in a branch that is turned off; any other way to
    register something is an item of its own."""
    found, decorators = set(), set()

    def called(node: ast.expr) -> str:
        return ast.unparse(node.func if isinstance(node, ast.Call) else node).rsplit(".", 1)[-1]

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for decorator in node.decorator_list:
                if called(decorator) == "tool":
                    decorators.add(id(decorator))
                    given: list[ast.expr] = []
                    if isinstance(decorator, ast.Call):
                        given = [k.value for k in decorator.keywords if k.arg == "name"]
                        given = given or decorator.args
                    found.add(ast.unparse(given[0]).strip("'\"") if given else node.name)
                elif called(decorator) in REGISTRATIONS:
                    decorators.add(id(decorator))
                    found.add(f"{called(decorator)} {node.name} in {module}")
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and called(node) in REGISTRATIONS
            and id(node) not in decorators
        ):
            found.add(f"{called(node)}() in {module}")
    return found


def scan_module(name: str, source: str, own: set[str], found: Items) -> None:
    tree = ast.parse(source)
    for imported in imports(tree):
        top = imported.split(".")[0]
        if top not in sys.stdlib_module_names and top not in own:
            found["libraries"].add(top)
        for client in CLIENTS:
            if f"{imported}.".startswith(f"{client}."):
                found["clients"].add(f"{name}: {client}")
    found["tables"] |= tables(tree)
    found["tools"] |= registrations(tree, name)


def owners(files: Mapping[str, Any], read: Any) -> dict[str, str]:
    """File -> the installed package whose RECORD names it."""
    owner = {}
    for path in files:
        match = PACKAGES_DIR.match(path)
        if match and re.fullmatch(r"[^/]+\.dist-info/METADATA", match[2]):
            name = re.search(rb"^Name: *(\S+)", read(path), re.MULTILINE)
            record = path.removesuffix("METADATA") + "RECORD"
            if not name or record not in files:
                raise UnreadableError(f"/{path}: no name or no RECORD")
            for row in csv.reader(read(record).decode().splitlines()):
                if not row[0].startswith((".", "/")):
                    owner[f"{match[1]}/{row[0]}"] = normal(name[1].decode())
    return owner


def scan(files: Mapping[str, Any], read: Any, lock: str) -> tuple[list[str], dict[str, Items]]:
    """(violations, found items by package) of a file system: ``files`` are its paths
    without the leading slash, ``read`` returns the bytes of one. Loose code that belongs
    to no package is under the package name ""."""
    wrong = [f"/{p}: forbidden until Gate β" for p in files if FORBIDDEN.search(p)]
    known, owner = third_party(lock), owners(files, read)
    ours = {name for name in owner.values() if name not in known}
    found: dict[str, Items] = {
        name: {"libraries": set(), "clients": set(), "tables": set(), "tools": set()}
        for name in ours
    }
    loose, modules = set(), dict[str, str]()
    for path in files:
        match = PACKAGES_DIR.match(path)
        # Compiled files count as the source they stand for.
        source = re.sub(r"__pycache__/([^/]+?)\.cpython-\d+(\.opt-\d)?\.pyc$", r"\1.py", path)
        package = owner.get(path) or (owner.get(source) if source in files else None)
        if package in ours and match:
            if path.endswith(".py"):
                modules[path] = match[2]
        elif package:
            continue
        elif match or (path.endswith(CODE) and not SYSTEM.match(path)):
            if source == path or source not in files:
                loose.add("/" + path)
        elif path.startswith(("usr/", "var/", "app/.venv/", "app/duckdb_extensions/")) and (
            not path.startswith("usr/local/lib/xomtra/")
        ):
            continue
        if FORBIDDEN.search(read(path).decode("utf-8", "replace")):
            wrong.append(f"/{path}: names what is forbidden until Gate β")
    own = {name.split("/")[0].removesuffix(".py") for name in modules.values()}
    for path, name in modules.items():
        module = name.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        scan_module(module, read(path).decode(), own, found[owner[path]])
    return wrong, found | {"": {"loose": loose}}


def compare(what: str, found: set[str], allowed: list[str]) -> Iterator[str]:
    for item in sorted(found - set(allowed)):
        yield f"{what}: {item} is not on the list"
    for item in sorted(set(allowed) - found):
        yield f"{what}: {item} is on the list and not in the image"


def check(
    image: str, found: dict[str, Items], served: dict[str, list[str]] | None, listed: dict[str, Any]
) -> list[str]:
    """Differences between the image and the list. ``served``: what its MCP server
    registers, None without one."""
    if image not in listed["images"]:
        return [f"image {image} is not on the list"]
    expected = listed["images"][image]
    wrong = list(compare("package", set(found) - {""}, expected["packages"]))
    wrong += compare("loose code", found[""]["loose"], expected["loose"])
    for name in sorted(set(found) & set(expected["packages"])):
        for kind in ("libraries", "clients", "tables"):
            wrong += compare(f"{name}, {kind}", found[name][kind], listed["packages"][name][kind])
        tools = listed["mcp"]["tools"] if name == "xomtra-mcp" else []
        wrong += compare(f"{name}, MCP tool in the code", found[name]["tools"], tools)
    if ("xomtra-mcp" in expected["packages"]) != (served is not None):
        wrong.append("MCP server: expected and not asked, or the other way round")
    for kind in listed["mcp"] if served is not None else ():
        wrong += compare(f"MCP server, {kind}", set((served or {})[kind]), listed["mcp"][kind])
    return wrong


def docker(*args: str, **kwargs: Any) -> str:
    done = subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        **kwargs,
    )
    return str(done.stdout)


def examine(reference: str) -> tuple[list[str], dict[str, Items], dict[str, list[str]] | None]:
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    container = docker("create", reference, "none").strip()
    try:
        with tempfile.TemporaryDirectory() as folder:
            archive = f"{folder}/image.tar"
            docker("export", "--output", archive, container)
            with tarfile.open(archive) as tar:
                files = {m.name.removeprefix("./"): m for m in tar if not m.isdir()}

                def read(path: str) -> bytes:
                    member = files[path]
                    if member.issym() or not (member.isfile() or member.islnk()):
                        return b""
                    content = tar.extractfile(member)
                    if content is None:
                        raise UnreadableError(f"/{path} cannot be read")
                    return content.read()

                wrong, found = scan(files, read, lock)
    finally:
        docker("rm", "--force", container)
    if not files:
        raise UnreadableError("the image has no files")
    if "xomtra-mcp" not in found:
        return wrong, found, None
    run = ("run", "--rm", "--network", "none", "--entrypoint", "python", reference, "-c", PROBE)
    lines = [x for x in docker(*run, timeout=120).splitlines() if x.startswith("CONTENTS ")]
    if len(lines) != 1:
        raise UnreadableError("the MCP server did not say what it registers")
    return wrong, found, json.loads(lines[0].removeprefix("CONTENTS "))


def main() -> int:
    image, reference = sys.argv[1:]
    # One list for both architectures of the add-on.
    image = re.sub(r"^(xomtra-addon)-(?:amd64|aarch64)$", r"\1", image)
    listed = tomllib.loads(LIST.read_text(encoding="utf-8"))
    wrong, found, served = examine(reference)
    wrong += check(image, found, served, listed)
    for line in wrong:
        print(f"::error::{image}: {line}")
    if wrong:
        print(f"See {LIST.relative_to(ROOT)} and docs/releasing.md, Contents of the images.")
        return 1
    print(f"{image}: contents as listed ({', '.join(sorted(set(found) - {''})) or 'no package'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
