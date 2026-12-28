"""What the tools read: views made from the contracts, for one caller at a time.

A view has only the columns whose meaning is confirmed and that are no personal data
(``Sensitivity.NONE``). The others are counted, not named, and no role gets them. The one
exception is the reconciliation: it compares the owner and says only that it differs.
"""

import contextlib
import json
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

from hacore.lake import LAKE_ALIAS
from spike.common.contract import Column, Sensitivity
from spike.common.store import LOADED, PULLS, TO, Stored, quoted
from spike.modules import applications, links
from spike.modules.profile import profile
from xomtra_mcp.data import QueryFailed, jsonable
from xomtra_mcp.policy import Access
from xomtra_mcp.sqlguard import SQLRejected, check

# SQL from names the contract has checked; the text of a caller passes the guard first.
# ruff: noqa: S608

Answer = dict[str, Any]
# What a tool that joins the sources reads: view -> (its name in the module, its columns).
BOTH = {
    "commvault_clients": (
        "clients",
        ("client_id", "host_name", "display_name", "ip", "os", "owner"),
    ),
    "cmdb_ci": (
        "items",
        ("ci_id", "fqdn", "name", "ip", "os", "owner", "status", "backup_required"),
    ),
}
# A link needs names and addresses only: no owner, no OS.
APPLICATIONS = {
    "commvault_clients": (
        "clients",
        ("client_id", "host_name", "display_name", "ip", "plan_id"),
    ),
    "cmdb_ci": ("items", ("ci_id", "fqdn", "name", "ip", "status", "backup_required")),
    "commvault_plans": ("plans", ("plan_id", "rpo_hours")),
    "commvault_jobs": ("jobs", ("job_id", "client_id", "status", "start_utc", "end_utc")),
    "cmdb_applications": ("applications", ("app_id", "status")),
    "cmdb_application_items": ("application_items", ("app_id", "ci_id")),
}
MAX_ANSWER = 5_000_000  # characters of the rows as JSON
MAX_REASONS = 20  # servers named for one application; how many there are, its counts say
# Errors about the text of the query. Any other could quote a value of the source.
SPEAKING = (duckdb.BinderException, duckdb.ParserException, duckdb.CatalogException)


def shown(stored: Stored) -> list[Column]:
    return [c for c in stored.dataset.columns if c.sensitivity is Sensitivity.NONE]


class Sources:
    """``con`` has the lake attached; a server gives one that is read only and locked."""

    def __init__(
        self, con: duckdb.DuckDBPyConnection, datasets: Sequence[Stored], seconds: float = 30.0
    ) -> None:
        self._con, self._seconds = con, seconds
        self.views = {f"{d.source}_{d.dataset.name}": d for d in datasets if shown(d)}
        if len(self.views) != len({d.table("silver") for d in datasets if shown(d)}):
            raise ValueError("two datasets have the same view")

    @contextlib.contextmanager
    def _cursor(self) -> Iterator[duckdb.DuckDBPyConnection]:
        """A session of its own, stopped after a time. What it says of an error is safe."""
        cursor = self._con.cursor()
        late = threading.Event()

        def stop() -> None:
            late.set()
            cursor.interrupt()

        timer = threading.Timer(self._seconds, stop)
        timer.daemon = True
        timer.start()
        problem = ""
        try:
            yield cursor
        except duckdb.Error as error:
            problem = f"The query failed ({type(error).__name__})"
            if late.is_set():
                problem = f"The query took more than {self._seconds:g} seconds"
            elif isinstance(error, SPEAKING):
                problem = str(error)
        else:
            # It can come between two queries, when there is nothing to interrupt.
            if late.is_set():
                problem = f"The query took more than {self._seconds:g} seconds"
        finally:
            timer.cancel()
            timer.join()
            cursor.close()
        if problem:
            # ``from None`` breaks the exception chain: the DuckDB error, whose text can
            # repeat a value from the data, is still the generator's handled exception
            # here, so without this the framework would log it in the traceback of the
            # tool error even though the client is shown only the kind (N467-1).
            raise QueryFailed(problem) from None

    def _expose(
        self,
        cursor: duckdb.DuckDBPyConnection,
        view: str,
        access: Access,
        name: str = "",
        needed: Sequence[str] = (),
    ) -> None:
        """The present rows as a view of this session; for a module the columns it needs."""
        stored = self.views[view]
        hidden = set(access.columns_hidden_in(view))
        columns = list(needed) or [c.name for c in self._columns(view, hidden)]
        present = "" if stored.time else f" WHERE {TO} IS NULL"
        cursor.execute(
            f'CREATE TEMP VIEW "{name or view}" AS '
            f"SELECT {quoted(columns)} FROM {stored.table('silver')}{present}"
        )

    def _columns(self, view: str, hidden: set[str]) -> list[Column]:
        return [c for c in shown(self.views[view]) if c.name.lower() not in hidden]

    def _join(
        self,
        cursor: duckdb.DuckDBPyConnection,
        access: Access,
        needs: Mapping[str, tuple[str, Sequence[str]]],
    ) -> None:
        """The tables of a module, or an error when the caller may not see what it uses.

        Leaving a column out would not do: without a name there is no link, and the answer
        would be full of false findings. Only the owner may be personal data."""
        for view, (name, needed) in needs.items():
            hidden = set(access.columns_hidden_in(view))
            usable = {c.name for c in self._columns(view, hidden)} | {
                c.name
                for c in self.views[view].dataset.columns
                if c.name == "owner" and c.sensitivity is Sensitivity.PII and c.name not in hidden
            }
            if not usable.issuperset(needed):
                raise ValueError(f"This answer needs columns of {view} that are not shown")
            self._expose(cursor, view, access, name, needed)

    def _texts(self, *columns: tuple[str, str]) -> list[str]:
        """Which of these (view, column) hold text of a source."""
        return [
            name
            for view, name in columns
            if any(c.name == name and c.untrusted_text for c in self.views[view].dataset.columns)
        ]

    def describe_source(self, access: Access) -> Answer:
        """The datasets a caller may read, how many rows they have and how fresh they are."""
        found = []
        with self._cursor() as cursor:
            for view in access.allowed_views:
                stored = self.views[view]
                present = "" if stored.time else f" FILTER (WHERE {TO} IS NULL)"
                row = cursor.execute(
                    f"SELECT count(*){present}, "
                    f"(SELECT max({LOADED}) FROM {LAKE_ALIAS}.bronze.{PULLS} "
                    "WHERE source = ? AND dataset = ?) "
                    f"FROM {stored.table('silver')}",
                    [stored.source, stored.dataset.name],
                ).fetchone()
                assert row is not None  # noqa: S101 (an aggregate has one row)
                kind = "events" if stored.time else "snapshot"
                found.append(
                    {"view": view, "source": stored.source, "kind": kind, "rows": row[0]}
                    | {"last_pull": jsonable(row[1])}
                )
        return {"datasets": found, "row_count": len(found)}

    def describe_dataset(self, access: Access, view: str) -> Answer:
        access.require_view(view)
        stored = self.views[view]
        columns = self._columns(view, set(access.columns_hidden_in(view)))
        names = {c.name for c in columns}
        return {
            "view": view,
            "key": list(stored.dataset.keys) if names.issuperset(stored.dataset.keys) else None,
            "time": stored.time if stored.time in names else None,
            "columns": [
                {
                    "name": c.name,
                    "type": str(c.type),
                    "always_there": c.required,
                    "untrusted_text": bool(c.untrusted_text),
                }
                for c in columns
            ],
            # Not by name: a name can already say too much.
            "columns_not_shown": len(stored.dataset.columns) - len(columns),
        }

    def describe_column(self, access: Access, view: str, column: str) -> Answer:
        """How full and how varied a column is. Of a text only the lengths, never a value."""
        access.require_view(view)
        columns = {c.name: c for c in self._columns(view, set(access.columns_hidden_in(view)))}
        if column not in columns:
            raise ValueError(f"No such column in {view}, or it is not shown")
        with self._cursor() as cursor:
            self._expose(cursor, view, access)
            row = next(r for r in profile(cursor, [view]) if r["column"] == column)
        return {k: jsonable(v) for k, v in row.items()} | {
            "view": view,
            "untrusted_text": bool(columns[column].untrusted_text),
        }

    def query_sql(self, access: Access, sql: str) -> Answer:
        query = check(sql, frozenset(access.allowed_views), max_rows=access.max_rows)
        # It makes names of columns out of values, and a name is not marked as untrusted text.
        for pivot in sqlglot.parse_one(query.sql, dialect="duckdb").find_all(exp.Pivot):
            if not pivot.args.get("unpivot"):
                raise SQLRejected("PIVOT is not available here: use GROUP BY and FILTER")
        with self._cursor() as cursor:
            for view in query.views:
                self._expose(cursor, view, access)
            result = cursor.execute(query.sql)
            described = [(d[0], str(d[1])) for d in result.description or []]
            rows = result.fetchmany(access.max_rows + 1)
        # Where a text of the result came from is not known, so one such column marks all.
        doubt = any(c.untrusted_text for v in query.views for c in shown(self.views[v]))
        texts = [n for n, kind in described if doubt and kind not in PLAIN]
        answer = [jsonable(row) for row in rows[: access.max_rows]]
        fits(answer)
        return {
            "columns": [name for name, _ in described],
            "rows": answer,
            "row_count": min(len(rows), access.max_rows),
            "truncated": len(rows) > access.max_rows,
            "untrusted_text": texts,
            "views": sorted(query.views),
        }

    def get_reconciliation(self, access: Access, kind: str | None = None) -> Answer:
        """What the backup server and the CMDB do not agree on. Needs both sources."""
        for view in BOTH:
            access.require_view(view)
        with self._cursor() as cursor:
            self._join(cursor, access, BOTH)
            pairs = links.link(cursor)
            findings = links.reconcile(cursor)
        counts: dict[str, int] = {}
        for finding in findings:
            counts[finding["kind"]] = counts.get(finding["kind"], 0) + 1
        if kind is not None and kind not in KINDS:
            raise ValueError(f"The kind must be one of {', '.join(KINDS)}")
        chosen = [f for f in findings if kind in (None, f["kind"])]
        return {
            "counts": counts,
            "findings": [jsonable(f) for f in chosen[: access.max_rows]],
            "row_count": min(len(chosen), access.max_rows),
            "truncated": len(chosen) > access.max_rows,
            # Not findings: a person has to say whether these are the same.
            "untrusted_text": self._texts(("commvault_clients", "client_id"), ("cmdb_ci", "ci_id")),
            "links_to_confirm": sum(p["state"] == "proposed" for p in pairs),
        }

    def get_application_backup(self, access: Access, state: str | None = None) -> Answer:
        """Which applications have a valid backup, at the time of the last pull of the jobs."""
        for view in APPLICATIONS:
            access.require_view(view)
        if state is not None and state not in STATES:
            raise ValueError(f"The state must be one of {', '.join(STATES)}")
        with self._cursor() as cursor:
            # One moment of the lake: a pull stored in between would mix two states.
            cursor.begin()
            pulled = self._pulls(cursor, APPLICATIONS)
            self._join(cursor, access, APPLICATIONS)
            links.link(cursor)
            as_of = int(pulled["commvault_jobs"].timestamp())
            found = applications.application_states(cursor, as_of)
            because: dict[str, list[Answer]] = {}
            for reason in applications.application_reasons(cursor):
                some = because.setdefault(reason["app_id"], [])
                if len(some) < MAX_REASONS:
                    some.append({"ci_id": reason["ci_id"], "state": reason["state"]})
        chosen = [f for f in found if state in (None, f["state"])]
        texts = self._texts(
            ("cmdb_applications", "app_id"),
            ("cmdb_application_items", "app_id"),
            ("cmdb_ci", "ci_id"),
            ("cmdb_application_items", "ci_id"),
        )
        answer = [f | {"because": because.get(f["app_id"], [])} for f in chosen[: access.max_rows]]
        fits(answer)
        return {
            # Not now: a backup after the last pull is not known here.
            "as_of": jsonable(pulled["commvault_jobs"]),
            # The jobs can be of today and the CMDB of last year.
            "last_pulls": {view: jsonable(at) for view, at in pulled.items()},
            "counts": {s: sum(f["state"] == s for f in found) for s in STATES},
            "untrusted_text": list(dict.fromkeys(texts)),
            "applications": answer,
            "row_count": min(len(chosen), access.max_rows),
            "truncated": len(chosen) > access.max_rows,
        }

    def _pulls(
        self, cursor: duckdb.DuckDBPyConnection, views: Iterable[str]
    ) -> dict[str, datetime]:
        """When each was last pulled. What never was is not known, so there is no answer."""
        found = {
            (source, dataset): at
            for source, dataset, at in cursor.execute(
                f"SELECT source, dataset, max({LOADED}) FROM {LAKE_ALIAS}.bronze.{PULLS} "
                "GROUP BY ALL"
            ).fetchall()
        }
        pulled = {}
        for view in views:
            stored = self.views[view]
            at = found.get((stored.source, stored.dataset.name))
            if at is None:
                raise ValueError(f"{view} was never pulled")
            pulled[view] = at
        return pulled


def fits(rows: Sequence[Any]) -> None:
    if len(json.dumps(rows, default=str)) > MAX_ANSWER:
        raise QueryFailed("The answer is too large: ask for fewer rows or columns")


STATES = ("invalid", "unknown", "valid", "not_concerned")
KINDS = ("client_without_ci", "ci_without_backup", "attribute_differs")
PLAIN = {
    *("BOOLEAN", "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "FLOAT", "DOUBLE"),
    *("UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT", "DATE", "TIME", "INTERVAL"),
    *("TIMESTAMP", "TIMESTAMP WITH TIME ZONE"),
}
