"""What the tools read: views made from the contracts, for one caller at a time.

A view has only the columns whose meaning is confirmed and that are no personal data
(``Sensitivity.NONE``). The others are counted, not named, and no role gets them. The one
exception is the reconciliation: it compares the owner and says only that it differs.
"""

import contextlib
import threading
from collections.abc import Iterator, Sequence
from typing import Any

import duckdb

from hacore.lake import LAKE_ALIAS
from spike.common.contract import Column, Sensitivity
from spike.common.store import LOADED, PULLS, TO, Stored, quoted
from spike.modules import links
from spike.modules.profile import profile
from xomtra_mcp.data import QueryFailed, jsonable
from xomtra_mcp.policy import Access
from xomtra_mcp.sqlguard import check

# SQL from names the contract has checked; the text of a caller passes the guard first.
# ruff: noqa: S608

Answer = dict[str, Any]
BOTH = ("commvault_clients", "cmdb_ci")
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
        finally:
            timer.cancel()
            timer.join()
            cursor.close()
        if problem:
            raise QueryFailed(problem)

    def _expose(
        self, cursor: duckdb.DuckDBPyConnection, view: str, access: Access, name: str = ""
    ) -> None:
        """The present rows as a view of this session; with ``name`` all columns, for a module."""
        stored = self.views[view]
        hidden = set(access.columns_hidden_in(view))
        columns = list(stored.columns) if name else [c.name for c in self._columns(view, hidden)]
        present = "" if stored.time else f" WHERE {TO} IS NULL"
        cursor.execute(
            f'CREATE TEMP VIEW "{name or view}" AS '
            f"SELECT {quoted(columns)} FROM {stored.table('silver')}{present}"
        )

    def _columns(self, view: str, hidden: set[str]) -> list[Column]:
        return [c for c in shown(self.views[view]) if c.name.lower() not in hidden]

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
        return {
            "view": view,
            "key": stored.dataset.key if stored.dataset.key in {c.name for c in columns} else None,
            "time": stored.time,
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
        with self._cursor() as cursor:
            for view in query.views:
                self._expose(cursor, view, access)
            result = cursor.execute(query.sql)
            described = [(d[0], str(d[1])) for d in result.description or []]
            rows = result.fetchmany(access.max_rows + 1)
        # Where a text of the result came from is not known, so one such column marks all.
        doubt = any(c.untrusted_text for v in query.views for c in shown(self.views[v]))
        texts = [n for n, kind in described if doubt and kind not in PLAIN]
        return {
            "columns": [name for name, _ in described],
            "rows": [jsonable(row) for row in rows[: access.max_rows]],
            "row_count": min(len(rows), access.max_rows),
            "truncated": len(rows) > access.max_rows,
            "untrusted_text": texts,
        }

    def get_reconciliation(self, access: Access, kind: str | None = None) -> Answer:
        """What the backup server and the CMDB do not agree on. Needs both sources."""
        for view in BOTH:
            access.require_view(view)
        with self._cursor() as cursor:
            for view, name in zip(BOTH, ("clients", "items"), strict=True):
                self._expose(cursor, view, access, name)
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
            "links_to_confirm": sum(p["state"] == "proposed" for p in pairs),
        }


KINDS = ("client_without_ci", "ci_without_backup", "attribute_differs")
PLAIN = {
    *("BOOLEAN", "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "FLOAT", "DOUBLE"),
    *("UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT", "DATE", "TIME", "INTERVAL"),
    *("TIMESTAMP", "TIMESTAMP WITH TIME ZONE"),
}
