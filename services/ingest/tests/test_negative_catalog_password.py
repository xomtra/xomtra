"""Independent negative test: the password of the catalog stays out of the log of ingest.

Written by a session other than the author of the fix (ADR 104 point 3). DuckDB repeats what
it was told to attach in the text of its error, and SQLMesh and the worker log that text when
the catalog is away. SQLMesh gets its connection from ``transform``, not from ``hacore.lake``.
"""

import logging
import traceback
from pathlib import Path

import pytest
from sqlmesh.core.config import DuckDBConnectionConfig

from hacore.lake import LakeSettings, install_extensions
from xomtra_ingest import transform

MARK = "zq9catalogword"


def settings(path: Path) -> LakeSettings:
    return LakeSettings(
        pg_host="127.0.0.1",
        pg_port=1,  # nobody listens
        pg_db="placeholder",
        pg_user="placeholder",
        pg_password=MARK,
        local_data_path=str(path),
    )


def test_what_sqlmesh_attaches_has_no_password(tmp_path: Path) -> None:
    catalogs = transform.lake_connection(settings(tmp_path)).catalogs or {}
    assert catalogs
    assert MARK not in str(catalogs)


def test_a_transform_without_the_catalog_logs_no_password(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    install_extensions()
    caplog.set_level(logging.DEBUG)
    state = DuckDBConnectionConfig(database=str(tmp_path / "state.db"))
    config = transform.build_config(transform.lake_connection(settings(tmp_path)), state)
    with pytest.raises(Exception) as error:  # noqa: PT011 - SQLMesh wraps it as it likes
        transform.apply_and_run(config)
    whole = "".join(traceback.format_exception(error.value))
    assert "onnect" in whole + caplog.text
    assert MARK not in whole + caplog.text
