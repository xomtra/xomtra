"""The synthetic backup server and CMDB, as the lake and the server of an instance (ADR 138).

The branch A3 of these sources is what a reader of both gets: the role comes from the policy
of the server, not from ``branches.yaml``. The lake has one pull of everything, at the time
the questions call now.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path

import duckdb

from hacore.lake import sql_literal
from spike.common import store
from spike.common.store import Stored
from spike.evaluation.development import ROLE, Generated, development
from spike.evaluation.harness import sha
from spike.evaluation.home import Place, fingerprint, not_installed, scratch
from spike.server.server import POLICY, PROFILE, build
from spike.synth import Shape, make
from spike.synth.tests import contracts
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.data import lockdown
from xomtra_mcp.identity import Identity
from xomtra_mcp.policy import Policy

BRANCH = "A3"
SHAPE = Shape()
DATASETS = (
    Stored("commvault", contracts.CLIENTS),
    Stored("commvault", contracts.PLANS),
    Stored("commvault", contracts.JOBS, "end_utc"),
    Stored("commvault", contracts.STORAGE, "time_utc"),
    Stored("cmdb", contracts.CI),
    Stored("cmdb", contracts.APPLICATIONS),
    Stored("cmdb", contracts.APPLICATION_ITEMS),
)


def write(con: duckdb.DuckDBPyConnection, shape: Shape) -> None:
    """What the sources give. What was planted stays outside: the answers are in it."""
    made = make(shape)
    tables = made["commcell"] | made["cmdb"] | {"ci": made["cmdb"]["items"]}
    for stored in DATASETS:
        rows = [
            {name: value for name, value in row.items() if value is not None}
            for row in tables[stored.dataset.name]
        ]
        store.write(con, stored, rows, shape.end)


@contextmanager
def lake(shape: Shape) -> Iterator[duckdb.DuckDBPyConnection]:
    """Read only and locked, as the server wants it, so in a file.

    The file loses its name as soon as it is open: a process that is killed leaves none."""
    with scratch() as folder:
        path = Path(folder) / "lake.db"
        file = sql_literal(str(path))
        with duckdb.connect(config={"temp_directory": folder}) as con:
            con.execute("SET TimeZone = 'UTC'")
            con.execute(f"ATTACH {file} AS lake")
            write(con, shape)
            con.execute("DETACH lake")
            con.execute(f"ATTACH {file} AS lake (READ_ONLY)")
            path.unlink()
            lockdown(con, [])
            yield con


def generated(source: str) -> Generated:
    """The set of one source and the fingerprint of the data, made once more for it."""
    with lake(SHAPE) as con:
        return Generated(development(SHAPE)[source], fingerprint(con))


def instance(con: duckdb.DuckDBPyConnection, names: Sequence[str]) -> Place:
    """The server of the spike over a lake that is read only and locked."""
    who = Identity(True, subject="evaluation", idp="dev", roles=(ROLE,))
    about = {
        "version": version("xomtra-mcp"),
        "policy": sha(POLICY.read_text("utf-8")),
        "guidelines": sha(PROFILE.read_text("utf-8")),
    }
    return Place(
        {name: build(con, DATASETS, MemoryAuditSink(), lambda: who) for name in names},
        lambda: {**about, "data": fingerprint(con)},
        {BRANCH: Policy.load(POLICY).roles[ROLE]},
        frozenset(f"{d.source}_{d.dataset.name}" for d in DATASETS),
        {BRANCH: ROLE},
    )


@contextmanager
def place(names: Sequence[str]) -> Iterator[Place]:
    not_installed()
    with lake(SHAPE) as con:
        yield instance(con, names)
