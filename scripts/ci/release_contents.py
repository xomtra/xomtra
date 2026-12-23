#!/usr/bin/env python3
"""What a published image contains, compared with the maintainer's list (ADR 144, 156).

    python3 scripts/ci/release_contents.py xomtra-mcp <image reference> [...]

No image contains the packages ``commvault`` and ``rdbms``, not even turned off: they belong
to another product. Until Gate β the data sources and MCP tools are exactly those of
``release_contents.toml``. An item that is not on the list fails, an item of the list that is
missing too, and so does everything that cannot be read. The finished image is examined,
not the repository: its file system from ``docker export``, and the tools the MCP
server in it registers.

A data source shows as a package, a file of ours, a dependency or library, a client of a
network or database, or a table. Files outside our packages count when neither another
package, the distribution nor Python brought them. Standard library only.
"""

from __future__ import annotations

import ast
import csv
import hashlib
import json
import posixpath
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
LIST = Path(__file__).with_suffix(".toml")
PYPI = "https://pypi.org/simple"
# cvpysdk is the vendor's own library.
FORBIDDEN = re.compile(rb"comm[\W_]*vault|cvpysdk", re.IGNORECASE)
# A word libraries and the distribution use in their texts: refused in every path, and in
# the content of every other file.
CONNECTOR = re.compile(rb"rdbms", re.IGNORECASE)
# Imports that can bring data in; any other library outside the standard one is listed by name.
CLIENTS = frozenset(
    """
    socket _socket ctypes socketserver http.server http.client urllib.request ftplib imaplib
    poplib smtplib xmlrpc.client sqlite3 multiprocessing.connection subprocess httpx httpx2
    requests urllib3 aiohttp websockets psycopg psycopg2 asyncpg pyodbc pymssql sqlalchemy
    fastmcp.Client fastmcp.client mcp.client _ctypes _sqlite3 _posixsubprocess
    _multiprocessing multiprocessing.managers xmlrpc.server wsgiref.simple_server
    urllib.robotparser dbm.sqlite3 pty webbrowser
    """.split()  # noqa: SIM905 - one word per name reads better
)
# Calls that reach out without such an import, and statements DuckDB reads elsewhere with.
CALLS = frozenset(
    """
    open_connection open_unix_connection create_connection create_datagram_endpoint
    create_subprocess_exec start_server start_unix_server create_subprocess_shell popen
    posix_spawn posix_spawnp execv execve execvp execvpe execl execle execlp execlpe spawnv
    spawnve spawnvp spawnvpe spawnl spawnle spawnlp spawnlpe subprocess_exec
    subprocess_shell forkpty get_server_certificate SocketHandler DatagramHandler
    SysLogHandler SMTPHandler HTTPHandler
    """.split()  # noqa: SIM905 - one word per name reads better
)
SQL_CLIENT = re.compile(
    r"""\b(ATTACH|INSTALL|LOAD)\s+['"{\w]|(?i:\b(attach)\s+['"])|\b(\w+_scan)\s*\("""
    r"""|(?i:\b(install|load)\s+['"]?(?:httpfs|postgres|mysql|sqlite|aws|azure|iceberg|delta))"""
    r"""|(?i:\b(?:read_\w+\s*\(\s*\[?|FROM|TO)\s*['"]"""
    r"""(https?|s3|gcs|gs|r2|azure|az|abfss?|hf)://)"""
)
PACKAGES_DIR = re.compile(r"^(.*/(?:site|dist)-packages)/(.+)$")
# Python itself, and the settings and records of the system. Their text is searched too.
SYSTEM = re.compile(
    r"usr/local/(?:lib/pkgconfig/|include/python|share/man/|man$)"
    r"|var/(?:lib/(?:dpkg|apt|pam|systemd)/|lib/shells\.state$|cache/|log/|spool/)"
    r"|(?:usr/)?lib/apk/|(?:proc|sys|dev)/|\.dockerenv$|root/\.[\w-]+$|etc/[^/]+$"
    r"|etc/(?:alternatives|apk|apt|dpkg|pam\.d|security|ssl|systemd)/"
    r"|etc/(?:default/locale$|rc[0-6S]\.d/|postgresql(?:-common)?/)|run/adduser$"
    r"|var/lib/(?:postgresql/17/main|ucf)/|usr/share/(?:info/dir$|man/)"
    r"|usr/s?bin/(?:n?awk|pager|which|rmt)$"
)
# Code nobody owns is not a setting or a record, except for what these images bring.
CODE = re.compile(rb"#!|\x7fELF|\x00asm")
CODE_NAME = re.compile(r"\.(?:pyc?|pyw|pth|so(?:\.[\d.]+)?|sh|bash|p[lm]|m?js|rb|lua|jar|whl)$")
SYSTEM_CODE = re.compile(
    r"var/lib/dpkg/info/|usr/sbin/policy-rc\.d$|usr/local/(?:lib/libpython3(?:\.\d+)?\.so(?:\.1\.0)?$"
    r"|bin/(?:python|idle|pydoc)3?(?:\.\d+)?(?:-config)?$)"
)
STDLIB = re.compile(
    r"usr/local/lib/python3\.\d+/(?:(lib-dynload)/([^/.]+)\.cpython-3\d+-\w+-linux-gnu\.so"
    r"|([^/.]+)(?:\.py|/.+)|(LICENSE)\.txt|(config-3)\.\d+-\w+-linux-gnu/.+)"
)
# In the directory of Python and not among the names of its modules.
STDLIB_MORE = re.compile(
    r"__hello__|__phello__|_sysconfigdata__linux_\w+-linux-gnu"
    r"|_(?:colorize|compression|opcode_metadata|pyrepl|android_support|apple_support|ios_support)"
)
DYNLOAD_MORE = re.compile(
    r"_ctypes_test|_xxtestfuzz|xxlimited(?:_35)?|xxsubtype|_interp(?:channels|queues|reters)"
    r"|_test(?:buffer|capi|clinic(?:_limited)?|externalinspection|importmultiple|internalcapi"
    r"|limitedcapi|multiphase|singlephase)"
)
REGISTRATIONS = frozenset(
    """
    tool resource prompt add_tool add_resource add_template add_resource_template add_prompt
    add_provider mount import_server from_function from_openapi from_fastapi as_proxy
    create_proxy add_middleware add_transform
    """.split()  # noqa: SIM905 - one word per name reads better
)
CREATE_TABLE = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:UNLOGGED\s+)?TABLE\b\s*(?:IF\s+NOT\s+EXISTS\s*)?"
    r"(?!IF\s)([^\s(,;]*)|\bMODEL\s*\(\s*name\s+([^\s,)]+)",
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
        found[kind] = [
            str(getattr(i, "uri", None) or getattr(i, "uri_template", None) or i.name)
            for i in items
        ]
    print("CONTENTS " + json.dumps(found))
asyncio.run(main())
"""
# Runs in the image as well, only its Python can read them: the compiled files that differ
# from what their source compiles to. Python would load them in its place.
BYTECODE = """
import importlib.util, json, marshal, re, sys
different = []
for compiled, source in json.load(sys.stdin):
    level = re.search(r"\\.opt-(\\d)\\.pyc$", compiled)
    with open(compiled, "rb") as file, open(source, "rb") as text:
        data = file.read()
        code = compile(
            text.read(), source, "exec", dont_inherit=True, optimize=int(level[1]) if level else 0
        )
    if data[:4] != importlib.util.MAGIC_NUMBER or marshal.loads(data[16:]) != code:
        different.append(compiled)
print("BYTECODE " + json.dumps(different))
"""
KINDS = ("files", "requires", "libraries", "clients", "tables", "registrations")
type Items = dict[str, set[str]]


class UnreadableError(Exception):
    """The image cannot be examined; the check fails."""


def normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def forbidden(content: bytes, name: re.Pattern[bytes] = FORBIDDEN) -> bool:
    """Also in UTF-16 and UTF-32."""
    return bool(name.search(content) or name.search(content.replace(b"\0", b"")))


def banned(paths: Iterable[str]) -> list[str]:
    names = (FORBIDDEN, CONNECTOR)
    return [
        f"/{p}: forbidden in a release" for p in paths if any(n.search(p.encode()) for n in names)
    ]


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


def texts(tree: ast.Module) -> Iterator[str]:
    """The texts of a module, constants put in. What is computed stays as ``{expression}``."""
    known = constant_names(tree)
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
            yield text
        elif isinstance(node, ast.Constant) and id(node) not in inside:
            yield str(node.value)


def scan_text(name: str, text: str, found: Items) -> None:
    """Tables and clients in a text of SQL; a computed table name belongs to its module."""
    for table, model in CREATE_TABLE.findall(text):
        item = (table or model or "{}").rsplit(".", 1)[-1].strip('"')
        found["tables"].add(f"{name}: {item}" if "{" in item else item)
    for match in SQL_CLIENT.finditer(text):
        kind = next(g for g in match.groups() if g)
        found["clients"].add(f"{name}: SQL {kind}")


def imports(tree: ast.Module) -> set[str]:
    """Every absolute import; an import by a computed name is ``<computed>``."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found |= {f"{node.module}.{alias.name}" for alias in node.names}
            if {"import_module", "run_path", "run_module"} & {a.name for a in node.names}:
                found.add("<computed>")
        elif isinstance(node, ast.Call):
            function = ast.unparse(node.func).rsplit(".", 1)[-1]
            if ast.unparse(node.func) in ("exec", "eval") or "runpy." in ast.unparse(node.func):
                found.add("<computed>")
            if function in ("import_module", "__import__"):
                first = node.args[0] if node.args else None
                plain = isinstance(first, ast.Constant) and isinstance(first.value, str)
                found.add(first.value if plain else "<computed>")  # type: ignore[union-attr]
    return found


def registrations(tree: ast.Module, module: str, found: Items) -> None:
    """MCP tools by their decorator, also in a branch that is turned off; every other use of
    a way to register something is an item of its own."""

    def last(node: ast.AST) -> str:
        return ast.unparse(node).rsplit(".", 1)[-1]

    seen = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for decorator in node.decorator_list:
                call = decorator if isinstance(decorator, ast.Call) else None
                target = call.func if call else decorator
                if last(target) == "tool":
                    given = [k.value for k in call.keywords if k.arg == "name"] if call else []
                    given = given or (call.args if call else [])
                    found["tools"].add(ast.unparse(given[0]).strip("'\"") if given else node.name)
                    seen.add(id(target))
    for node in ast.walk(tree):
        name = ""
        if isinstance(node, ast.Attribute) and id(node) not in seen:
            name = node.attr
        elif isinstance(node, ast.Name) and id(node) not in seen:
            name = node.id if node.id not in ("tool", "resource", "prompt") else ""
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("fastmcp"):
            name = next((a.name for a in node.names if a.name in REGISTRATIONS), "")
        elif isinstance(node, ast.Call) and last(node.func) in ("getattr", "attrgetter"):
            words = [a.value for a in node.args if isinstance(a, ast.Constant)]
            name = next((str(w) for w in words if w in REGISTRATIONS), "")
        elif isinstance(node, ast.Call) and last(node.func) == "FastMCP":
            for word in {k.arg for k in node.keywords} - {
                "name",
                "instructions",
                "auth",
                "mask_error_details",
            }:
                found["registrations"].add(f"{module}: FastMCP({word or '**'})")
        if name in REGISTRATIONS:
            found["registrations"].add(f"{module}: {name}")


def scan_module(name: str, source: str, own: set[str], found: Items) -> None:
    tree = ast.parse(source)
    for imported in imports(tree):
        top = imported.split(".")[0]
        if imported == "<computed>":
            top = f"{name}: {imported}"
        if top not in sys.stdlib_module_names and top not in own:
            found["libraries"].add(top)
        for client in CLIENTS:
            # The package alone reaches its modules once another module has loaded them.
            if f"{imported}.".startswith(f"{client}.") or imported == client.split(".")[0]:
                found["clients"].add(f"{name}: {client}")
        # The package of these is everywhere and does not reach out.
        if imported == "os.system" or f"{imported}.".startswith("logging.handlers."):
            found["clients"].add(f"{name}: {imported}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute | ast.Name):
            word = node.attr if isinstance(node, ast.Attribute) else node.id
            if word in CALLS or word == "system":
                found["clients"].add(f"{name}: {word}")
    for text in texts(tree):
        scan_text(name, text, found)
    registrations(tree, name, found)


def distribution(files: Mapping[str, Any], read: Any) -> set[str]:
    """The files of the Debian or Alpine packages, /bin and /usr/bin taken as one."""
    known = set()
    for path in files:
        if re.fullmatch(r"var/lib/dpkg/info/[^/]+\.list", path):
            known |= {merged(line.lstrip("/")) for line in read(path).decode().splitlines()}
        elif re.fullmatch(r"(usr/)?lib/apk/db/installed", path):
            folder = ""
            for line in read(path).decode().splitlines():
                if line.startswith("F:"):
                    folder = line[2:]
                elif line.startswith("R:"):
                    known.add(merged(f"{folder}/{line[2:]}".lstrip("/")))
    return known


def brought(path: str, content: bytes) -> bool:
    """Whether Python or the system put this file there without a package: by its place, and
    outside the places of their own code only while it is no code."""
    module = STDLIB.fullmatch(path)
    if module:
        name = module[2] or module[3]
        more = DYNLOAD_MORE if module[1] else STDLIB_MORE
        return not name or name in sys.stdlib_module_names or bool(more.fullmatch(name))
    # On Alpine the install script of busybox makes the links to it, no record names them.
    busybox = content == b"/bin/busybox" and re.fullmatch(r"(?:usr/)?s?bin/[^/]+", path)
    if busybox or SYSTEM_CODE.match(path):
        return True
    return bool(SYSTEM.match(path)) and not (CODE.match(content) or CODE_NAME.search(path))


def source_of(path: str) -> str:
    return re.sub(r"__pycache__/([^/]+?)\.cpython-\d+(\.opt-\d)?\.pyc$", r"\1.py", path)


def merged(path: str) -> str:
    return re.sub(r"^usr/(?=s?bin/|lib(?:64)?/)", "", path)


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
                owned = posixpath.normpath(posixpath.join(match[1], row[0]))
                owner[owned] = normal(name[1].decode())
    return owner


def library(path: str, files: Mapping[str, Any], owner: dict[str, str], known: set[str]) -> bool:
    """A file of a package from PyPI in its own place, also compiled: no RECORD names those."""
    source = source_of(path)
    package = owner.get(path) or (owner.get(source) if source in files else None)
    return package in known and bool(PACKAGES_DIR.match(path))


def unchanged(paths: list[str], files: Mapping[str, Any], read: Any) -> set[str]:
    """Which of the paths are still what their Debian package brought: its checksums, those of
    the settings in the record of all packages. /bin and /usr/bin count as one."""
    sums = set()
    for path in files:
        if re.fullmatch(r"var/lib/dpkg/info/[^/]+\.md5sums", path):
            sums |= set(re.findall(r"^([0-9a-f]{32}) +(\S.*)$", read(path).decode(), re.MULTILINE))
        elif path == "var/lib/dpkg/status":
            found = re.findall(r"^ /(\S+) ([0-9a-f]{32})\b", read(path).decode(), re.MULTILINE)
            sums |= {(checksum, name) for name, checksum in found}
    known = {(checksum, merged(name)) for checksum, name in sums}
    return {
        path
        for path in paths
        if (hashlib.md5(read(path), usedforsecurity=False).hexdigest(), merged(path)) in known
    }


def scan(files: Mapping[str, Any], read: Any, lock: str) -> tuple[list[str], dict[str, Items]]:
    """(violations, found items by package) of a file system: ``files`` are its paths
    without the leading slash, ``read`` returns the bytes of one. Loose files that belong
    to no package are under the package name ""."""
    wrong = banned(files)
    wrong += [f"/{p}: names what is forbidden" for p in files if forbidden(read(p))]
    known, owner = third_party(lock), owners(files, read)
    system, loose = distribution(files, read), set()
    found: dict[str, Items] = {
        name: {kind: set() for kind in (*KINDS, "tools")}
        for name in owner.values()
        if name not in known
    }
    own: dict[str, str] = {}
    for path in files:
        match = PACKAGES_DIR.match(path)
        # Compiled files count as the source they stand for.
        source = source_of(path)
        package = owner.get(path) or (owner.get(source) if source in files else None)
        if path in owner and package in found and match:
            own[path] = match[2]
        elif path in owner and package in found:
            loose.add("/" + path)  # what a package of ours puts elsewhere, such as a command
        elif (
            not package
            and not (source != path and source in files)
            and (match or not (merged(path) in system or brought(source, read(path))))
        ):
            loose.add("/" + path)
    named = [path for path in files if forbidden(read(path), CONNECTOR)]
    debian = unchanged(named, files, read)
    for path in named:
        if not (
            library(path, files, owner, known)
            or path in debian
            or re.fullmatch(r"var/lib/dpkg/(?:status|available)(?:-old)?", path)
        ):
            wrong.append(f"/{path}: names what is forbidden")
    ours = {re.split(r"[/.]", name)[0] for name in own.values()}
    for path, name in own.items():
        items = found[owner[path]]
        if ".dist-info/" in name:
            if name.endswith("/METADATA"):
                wanted = re.findall(rb"^Requires-Dist: *([\w.-]+)", read(path), re.MULTILINE)
                items["requires"] |= {normal(w.decode()) for w in wanted}
            continue
        items["files"].add(name)
        if name.endswith(".py"):
            module = name.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
            scan_module(module, read(path).decode(), ours, items)
        elif name.endswith(".sql"):
            scan_text(name, read(path).decode(), items)
    return wrong, found | {"": {"loose": loose}}


def matches(item: str, pattern: str) -> bool:
    parts = {"**": ".*", "*": "[^/]*", "[0-9]": "[0-9]"}
    regex = "".join(parts.get(p) or re.escape(p) for p in re.split(r"(\*\*?|\[0-9\])", pattern))
    return bool(re.fullmatch(regex, item, re.DOTALL))


def compare(what: str, found: set[str], allowed: list[str]) -> Iterator[str]:
    """An entry with ``*`` is a pattern: ``*`` is a part of one name, ``**`` any path."""
    patterns = [a for a in allowed if "*" in a]
    covered = {f for f in found if any(matches(f, a) for a in patterns)}
    used = {a for a in patterns if any(matches(f, a) for f in found)}
    for item in sorted(found - covered - set(allowed)):
        yield f"{what}: {item} is not on the list"
    for item in sorted(set(allowed) - found - used):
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
    wrong += compare("loose file", found[""]["loose"], expected["loose"])
    for name in sorted(set(found) & set(expected["packages"])):
        for kind in KINDS:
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


def compiled(files: Mapping[str, Any], found: dict[str, Items]) -> list[tuple[str, str]]:
    """The compiled files beside a source of ours, each with that source."""
    modules = {name for items in found.values() for name in items.get("files", ())}
    pairs = []
    for path in files:
        source = source_of(path)
        match = PACKAGES_DIR.match(source)
        listed = "/" + source in found[""]["loose"] or bool(match and match[2] in modules)
        if source != path and source in files and listed:
            pairs.append((f"/{path}", f"/{source}"))
    return pairs


def ask(reference: str, word: str, *python: str, **kwargs: Any) -> Any:
    """What a program prints that runs with the Python of the image, without a network."""
    run = ("run", "--rm", "--network", "none", "--entrypoint", "python")
    answer = docker(*run, *(["--interactive"] if kwargs else []), reference, *python, **kwargs)
    lines = [x for x in answer.splitlines() if x.startswith(word)]
    if len(lines) != 1:
        raise UnreadableError(f"no answer of the image ({word.strip()})")
    return json.loads(lines[0].removeprefix(word))


def examine(reference: str) -> tuple[list[str], dict[str, Items], dict[str, list[str]] | None]:
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    container = docker("create", reference, "none").strip()
    try:
        with tempfile.TemporaryDirectory() as folder:
            archive = f"{folder}/image.tar"
            docker("export", "--output", archive, container)
            with tarfile.open(archive) as tar:
                members = {m.name.removeprefix("./"): m for m in tar}
                files = {p: m for p, m in members.items() if not m.isdir()}

                def read(path: str) -> bytes:
                    member = files[path]
                    if member.issym():
                        if PACKAGES_DIR.match(path):
                            raise UnreadableError(f"/{path} is a link")
                        return member.linkname.encode()
                    if not (member.isfile() or member.islnk()):
                        return b""
                    content = tar.extractfile(member)
                    if content is None:
                        raise UnreadableError(f"/{path} cannot be read")
                    return content.read()

                wrong, found = scan(files, read, lock)
                wrong += banned(p for p, m in members.items() if m.isdir())
    finally:
        docker("rm", "--force", container)
    settings = docker("image", "inspect", reference).encode()
    if FORBIDDEN.search(settings) or CONNECTOR.search(settings):
        wrong.append("the settings of the image name what is forbidden")
    if not files:
        raise UnreadableError("the image has no files")
    if pairs := compiled(files, found):
        python = ("-I", "-S", "-c", BYTECODE)
        different = ask(reference, "BYTECODE ", *python, input=json.dumps(pairs), timeout=300)
        wrong += [f"{path}: compiled from another source" for path in different]
    if "xomtra-mcp" not in found:
        return wrong, found, None
    return wrong, found, ask(reference, "CONTENTS ", "-c", PROBE, timeout=120)


def main() -> int:
    names, references = sys.argv[1::2], sys.argv[2::2]
    if not names or len(names) != len(references):
        raise SystemExit("usage: release_contents.py <image> <reference> [...]")
    listed = tomllib.loads(LIST.read_text(encoding="utf-8"))
    failed = False
    for name, reference in zip(names, references, strict=True):
        # One list for both architectures of the add-on.
        image = re.sub(r"^(xomtra-addon)-(?:amd64|aarch64)$", r"\1", name)
        wrong, found, served = examine(reference)
        wrong += check(image, found, served, listed)
        for line in wrong:
            print(f"::error::{image}: {line}")
        if not wrong:
            packages = ", ".join(sorted(set(found) - {""})) or "no package"
            print(f"{image}: contents as listed ({packages})")
        failed = failed or bool(wrong)
    if failed:
        print(f"See {LIST.relative_to(ROOT)} and docs/releasing.md, Contents of the images.")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
