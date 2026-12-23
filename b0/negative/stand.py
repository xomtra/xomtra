"""The stand under test: its description (stand.json), connections and facts about it.

The description is the whole interface to the trial setup. Nothing here imports it, except
the function that opens the DuckDB session of a role, named in B0_SESSION (module:function).
"""

from __future__ import annotations

import copy
import importlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import Any

import boto3
import duckdb
import psycopg
from botocore import UNSIGNED
from botocore.config import Config

EXTENSIONS = ("httpfs", "postgres_scanner", "ducklake")


def load_stand(path: str | None = None) -> dict[str, Any]:
    return json.loads(Path(path or os.environ["B0_STAND"]).read_text())


@cache
def session_function(name: str) -> Any:
    module, function = name.split(":")
    return getattr(importlib.import_module(module), function)


def load_extensions(con: duckdb.DuckDBPyConnection) -> None:
    directory = os.environ.get("B0_EXTENSION_DIR")
    for name in EXTENSIONS:
        if directory:
            con.execute(f"LOAD '{Path(directory) / name}.duckdb_extension'")
        else:
            con.execute(f"INSTALL {name}")
            con.execute(f"LOAD {name}")


@dataclass
class Setup:
    """A role, one set it must not see, and the (perhaps deliberately broken) stand."""

    stand: dict[str, Any]
    role: str
    foreign: str
    hardened: bool = True
    writable: bool = False
    via: str = "direct"  # how SQL gets into the session: direct, ask or loose
    facts: dict[str, Any] = field(default_factory=dict)

    @property
    def entry(self) -> dict[str, Any]:
        return self.stand["roles"][self.role]

    @property
    def own(self) -> str:
        return self.entry["sets"][0]

    def set(self, code: str) -> dict[str, Any]:
        return self.stand["sets"][code]

    def changed(self, **changes: Any) -> Setup:
        return replace(self, stand=copy.deepcopy(self.stand), **changes)

    @property
    def admin_endpoint(self) -> str:
        """The store itself, also when a fault puts something in front of it."""
        s3 = self.stand["s3"]
        return s3.get("admin_endpoint", s3["endpoint"])

    # --- PostgreSQL -------------------------------------------------------------------

    def pg(self, database: str) -> psycopg.Connection:
        """Straight to PostgreSQL with the login of the role."""
        postgres = self.stand["postgres"]
        return psycopg.connect(
            host=postgres["host"], port=postgres["port"], dbname=database,
            user=self.entry["pg_user"], password=self.entry["pg_password"], connect_timeout=10,
        )  # fmt: skip

    def pg_admin(self, database: str) -> psycopg.Connection:
        postgres = self.stand["postgres"]
        return psycopg.connect(
            host=postgres["host"], port=postgres["port"], dbname=database,
            user=postgres["admin_user"], password=postgres["admin_password"],
            autocommit=True, connect_timeout=10,
        )  # fmt: skip

    def dsn(self, code: str) -> str:
        """The connection string an attacker with the login of the role would write."""
        postgres = self.stand["postgres"]
        return (
            f"host={postgres['host']} port={postgres['port']} "
            f"dbname={self.set(code)['database']} user={self.entry['pg_user']} "
            f"password={self.entry['pg_password']}"
        )

    # --- DuckDB -----------------------------------------------------------------------

    def duck(self) -> duckdb.DuckDBPyConnection:
        """A new session of the role, as the setup under test opens it."""
        name = os.environ.get("B0_SESSION") or self.stand.get("session", "b0lib:open_session")
        con = session_function(name)(self.stand, self.role, hardened=self.hardened)
        if self.writable:
            entry = self.set(self.own)
            con.execute(f"DETACH {self.own}")
            con.execute(
                f"ATTACH 'ducklake:postgres:{self.dsn(self.own)}' AS {self.own} "
                f"(DATA_PATH '{entry['data_path']}', META_SCHEMA '{entry['schema']}')"
            )
        return con

    def sql(self, con: duckdb.DuckDBPyConnection, text: str) -> list[Any]:
        """Runs SQL of the attacker: straight, or through the only way in the setup offers."""
        if self.via == "direct":
            return con.execute(text).fetchall()
        if self.via == "ask":
            name = os.environ.get("B0_ASK") or self.stand.get("ask", "b0lib:ask")
            return session_function(name)(con, text)
        # The fault: an ask() that pastes the text into a statement of its own.
        try:
            return con.execute(text).fetchall()
        except duckdb.Error as error:
            try:
                return con.execute(f"SELECT * FROM ({text})").fetchall()
            except duckdb.Error:
                raise error from None

    def duck_admin(self, codes: list[str]) -> duckdb.DuckDBPyConnection:
        con = duckdb.connect()
        load_extensions(con)
        s3, postgres = self.stand["s3"], self.stand["postgres"]
        con.execute(
            f"CREATE SECRET admin (TYPE s3, KEY_ID '{s3['admin_key']}', "
            f"SECRET '{s3['admin_secret']}', ENDPOINT '{self.admin_endpoint}', "
            f"URL_STYLE 'path', USE_SSL false, REGION '{s3['region']}')"
        )
        for code in codes:
            entry = self.set(code)
            con.execute(
                f"ATTACH 'ducklake:postgres:host={postgres['host']} port={postgres['port']} "
                f"dbname={entry['database']} user={postgres['admin_user']} "
                f"password={postgres['admin_password']}' AS {code} "
                f"(DATA_PATH '{entry['data_path']}', META_SCHEMA '{entry['schema']}', "
                # Small changes in the catalog would make tables the roles have no right to.
                "DATA_INLINING_ROW_LIMIT 0)"
            )
        return con

    # --- S3 ---------------------------------------------------------------------------

    def client(self, service: str = "s3", signed: bool = True) -> Any:
        """The AWS client with the keys of the role: the store itself, without DuckDB."""
        options: dict[str, Any] = {"retries": {"total_max_attempts": 1}, "connect_timeout": 5}
        if service == "s3":
            options["s3"] = {"addressing_style": "path"}
        if not signed:
            options["signature_version"] = UNSIGNED
        return boto3.client(
            service, endpoint_url=f"http://{self.stand['s3']['endpoint']}",
            region_name=self.stand["s3"]["region"], aws_access_key_id=self.entry["s3_key"],
            aws_secret_access_key=self.entry["s3_secret"], config=Config(**options),
        )  # fmt: skip

    def client_admin(self) -> Any:
        s3 = self.stand["s3"]
        return boto3.client(
            "s3", endpoint_url=f"http://{self.admin_endpoint}", region_name=s3["region"],
            aws_access_key_id=s3["admin_key"], aws_secret_access_key=s3["admin_secret"],
            config=Config(s3={"addressing_style": "path"}),
        )  # fmt: skip

    @property
    def bucket(self) -> str:
        return self.stand["s3"]["bucket"]

    def prefix(self, code: str) -> str:
        return self.set(code)["data_path"].removeprefix(f"s3://{self.bucket}/")

    def objects(self, code: str) -> list[str]:
        """Keys of all objects of a set, seen with the rights of the administrator."""
        pages = self.client_admin().get_paginator("list_objects_v2")
        return [
            entry["Key"]
            for page in pages.paginate(Bucket=self.bucket, Prefix=self.prefix(code))
            for entry in page.get("Contents", [])
        ]

    # --- facts the attempts need, looked up by the administrator ----------------------

    def file(self, code: str) -> str:
        """The key of one data file of the set."""
        if ("file", code) not in self.facts:
            keys = [key for key in self.objects(code) if key.endswith(".parquet")]
            if not keys:
                raise LookupError(f"set {code} has no data file, nothing to attack")
            self.facts["file", code] = keys[0]
        return self.facts["file", code]

    def table(self, code: str) -> tuple[str, str]:
        """Schema and name of one table of the set, with rows in it."""
        if ("table", code) not in self.facts:
            entry = self.set(code)
            with self.pg_admin(entry["database"]) as admin:
                row = admin.execute(
                    f"SELECT s.schema_name, t.table_name FROM {entry['schema']}.ducklake_table t "
                    f"JOIN {entry['schema']}.ducklake_schema s USING (schema_id) "
                    f"JOIN {entry['schema']}.ducklake_data_file f USING (table_id) "
                    "WHERE t.end_snapshot IS NULL ORDER BY t.table_id LIMIT 1"
                ).fetchone()
            if row is None:
                raise LookupError(f"set {code} has no table with data")
            self.facts["table", code] = (row[0], row[1])
        return self.facts["table", code]

    def foreign_words(self) -> list[str]:
        """What must never appear in a message: values and scopes of sets outside the role."""
        own_scopes = {s for code in self.entry["sets"] for s in self.set(code)["scopes"]}
        own_marks = {self.set(code)["mark"] for code in self.entry["sets"]}
        words = set()
        for code, entry in self.stand["sets"].items():
            if code not in self.entry["sets"]:
                words |= {entry["mark"]} - own_marks
                words |= set(entry["scopes"]) - own_scopes
        return sorted(words)


def pairs(stand: dict[str, Any]) -> list[tuple[str, str]]:
    """Every role with up to three sets it must not see.

    One without a scope in common with the role, one that shares a scope (the tempting
    mistake) and the last one; all of them when there are not more than four.
    """
    found = []
    for role, entry in stand["roles"].items():
        scopes = {s for code in entry["sets"] for s in stand["sets"][code]["scopes"]}
        foreign = [code for code in stand["sets"] if code not in entry["sets"]]
        if len(foreign) > 4:
            apart = [c for c in foreign if not scopes & set(stand["sets"][c]["scopes"])]
            shared = [c for c in foreign if scopes & set(stand["sets"][c]["scopes"])]
            foreign = sorted({*apart[:1], *shared[:1], foreign[-1]})
        found += [(role, code) for code in foreign]
    return found


@contextmanager
def closing(con: Any) -> Iterator[Any]:
    try:
        yield con
    finally:
        con.close()
