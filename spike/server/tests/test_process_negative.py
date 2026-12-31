"""The memory of a process that serves MCP holds no secret of a source (ADR 139 part B).

Written by another session than the author of the server (ADR 104). A list of places to look at
misses the place nobody thought of. So the process is started as an installation has to start it,
answers over MCP, and is then read whole from outside, with its environment, its arguments and
every file it may read in its own folders. The secrets are looked for as they are and in the
forms a program gives them. To show that this finds them, the same is done with a secret put
where a look at the environment, the open files and ``duckdb_secrets()`` sees nothing.
"""

import asyncio
import base64
import json
import os
import secrets
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from fastmcp import Client

from hacore.lake import connect_local, install_extensions
from spike.common.store import Stored
from spike.server.server import build
from spike.synth.tests import contracts
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.data import lockdown
from xomtra_mcp.identity import Identity

ROOT = Path(__file__).parents[3]
DATASETS = (
    Stored("commvault", contracts.CLIENTS),
    Stored("commvault", contracts.PLANS),
    Stored("commvault", contracts.JOBS, "end_utc"),
    Stored("cmdb", contracts.CI),
    Stored("cmdb", contracts.APPLICATIONS),
    Stored("cmdb", contracts.APPLICATION_ITEMS),
)
CALLS: dict[str, dict[str, Any]] = {
    "whoami": {},
    "describe_source": {},
    "describe_dataset": {"view": "cmdb_ci"},
    "describe_column": {"view": "cmdb_ci", "column": "name"},
    "query_sql": {"sql": "SELECT * FROM commvault_clients"},
    "get_reconciliation": {},
    "get_application_backup": {},
}
# Where a secret can be that no list of the usual places has.
HIDING = ("module", "attached", "variable", "removed", "encoded", "closed_file")
BLOCK = 1 << 20


def forms(secret: str) -> set[bytes]:
    """As it is, and as a header, an address, a debugger or a UTF-16 driver has it."""
    plain = secret.encode()
    found = {plain, plain.hex().encode(), quote(secret, safe="").encode(), plain[::-1]}
    found.add(secret.encode("utf-16-le"))
    for shift in range(3):  # what of base64 does not depend on the text before and after
        coded = base64.b64encode(b"\0" * shift + plain)
        found.add(coded[4 if shift else 0 : -4])
    return found


def hidden(secret: str) -> str:
    """And back. The order to the process must not be what is found there later."""
    return "".join(chr(ord(letter) ^ 1) for letter in secret)


def holds(pid: int, wanted: set[bytes]) -> bool:
    """Reads every part of the memory that the process may read itself."""
    longest = max(map(len, wanted))
    parts = 0
    with Path(f"/proc/{pid}/maps").open() as maps, Path(f"/proc/{pid}/mem").open("rb", 0) as memory:
        for line in maps.read().splitlines():
            span, rights, *_ = line.split()
            if rights[0] != "r" or line.endswith(("[vvar]", "[vsyscall]", "[vvar_vclock]")):
                continue
            first, last = (int(part, 16) for part in span.split("-"))
            rest = b""
            while first < last:
                try:
                    memory.seek(first)
                    block = memory.read(min(BLOCK, last - first))
                except OSError:  # a part of a file behind its end
                    break
                if not block:
                    break
                parts += 1
                if any(word in rest + block for word in wanted):
                    return True
                rest, first = block[-longest:], first + len(block)
    assert parts > 100, "the memory was not read"
    return False


async def serve(orders: dict[str, Any]) -> None:
    """In the process of the server: answers every tool once and waits to be read."""
    lake, planted, kind = (
        Path(orders["lake"]),
        hidden(orders.get("planted", "")),
        orders.get("kind"),
    )
    files = f"{lake}/data/"
    con = connect_local(
        str(lake / "lake.ducklake"), files, extension_dir=orders["extensions"], read_only=True
    )
    kept: Any = None
    if kind == "module":
        contracts.password = planted  # type: ignore[attr-defined]
    elif kind == "attached":  # as the address of a database would be
        con.execute(f"ATTACH ':memory:' AS \"password={planted}\"")
    elif kind == "variable":
        con.execute(f"SET VARIABLE password = '{planted}'")
    elif kind == "removed":
        kept = os.environ.pop("PLANTED")
    elif kind == "encoded":
        kept = base64.b64encode(f"reader:{planted}".encode())
    elif kind == "closed_file":
        kept = await asyncio.to_thread(Path("token").read_text, "utf-8")
        await asyncio.to_thread(os.unlink, "token")
    orders.clear()
    del planted
    lockdown(con, [files])
    who = Identity(True, subject="u1", idp="dev", roles=("xomtra.Admin",))
    async with Client(build(con, DATASETS, MemoryAuditSink(), lambda: who)) as client:
        assert {t.name for t in await client.list_tools()} == set(CALLS)
        for name, arguments in CALLS.items():
            assert (await client.call_tool(name, arguments)).structured_content
        print("ready", flush=True)
        await asyncio.to_thread(sys.stdin.readline)
    del kept


@contextmanager
def started(lake: Path, folder: Path, planted: str = "", kind: str = "") -> Iterator[int]:
    folder.mkdir()
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "PYTHONPATH": os.pathsep.join([str(ROOT), *filter(None, sys.path)]),
    }
    extensions = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR")
    orders = {
        "lake": str(lake),
        "extensions": extensions or str(Path.home() / ".duckdb/extensions"),
        "kind": kind,
    }
    if kind == "removed":
        environment["PLANTED"] = planted
    elif kind == "closed_file":
        (folder / "token").write_text(planted)
    elif kind:
        orders["planted"] = hidden(planted)
    with subprocess.Popen(  # noqa: S603
        [sys.executable, __file__],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=environment,
        cwd=folder,
    ) as process:
        assert process.stdin is not None
        assert process.stdout is not None
        process.stdin.write(json.dumps(orders) + "\n")
        process.stdin.flush()
        try:
            assert process.stdout.readline() == "ready\n"
            yield process.pid
        finally:
            process.kill()


@pytest.fixture(scope="module")
def sources(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, set[str]]:
    """A lake that the connectors filled with a token and a password, and those two."""
    from spike import rehearsal
    from spike.rdbms.tests.postgres import PASSWORD
    from spike.synth import Shape, make

    if not os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR"):
        install_extensions()
    folder, rest = tmp_path_factory.mktemp("lake"), tmp_path_factory.mktemp("sources")
    token, shape = secrets.token_hex(16), Shape(clients=60, days=21)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rehearsal, "TOKEN", token)
        con = rehearsal.lake(folder, os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR"))
        (done,) = rehearsal.nights(con, make(shape), shape, 1, rest)
        con.close()
    assert not done["failed"]
    return folder, {token, PASSWORD}


def test_the_memory_of_the_server_has_no_secret_of_a_source(
    sources: tuple[Path, set[str]], tmp_path: Path
) -> None:
    lake, known = sources
    wanted = set().union(*map(forms, known))
    folder = tmp_path / "server"
    with started(lake, folder) as pid:
        assert not holds(pid, wanted)
        for name in ("environ", "cmdline"):
            text = Path(f"/proc/{pid}/{name}").read_bytes()
            assert not [w for w in wanted if w in text]
        opened = {p.resolve() for p in Path(f"/proc/{pid}/fd").iterdir()}
        files = opened | {f for place in (folder, lake) for f in place.rglob("*")}
        for file in (f for f in files if f.is_file()):
            assert not [w for w in wanted if w in file.read_bytes()], file


@pytest.mark.parametrize("kind", HIDING)
def test_a_secret_in_an_unusual_place_would_be_seen(
    sources: tuple[Path, set[str]], tmp_path: Path, kind: str
) -> None:
    planted = secrets.token_hex(16)
    with started(sources[0], tmp_path / "server", planted, kind) as pid:
        assert holds(pid, forms(planted))
        assert not holds(pid, forms(secrets.token_hex(16)))


if __name__ == "__main__":
    asyncio.run(serve(json.loads(sys.stdin.readline())))
