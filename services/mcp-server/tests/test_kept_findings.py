"""Findings kept after a zero without a reason are marked wherever findings are read
(ADR 165 point 12)."""

import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import hacore
import xomtra_mcp
from hacore.lake import connect_local
from xomtra_mcp.admin.analysis import MemorySettingsStore
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.brief import MAX_SENTENCES, compose
from xomtra_mcp.data import DataAccess

from .conftest import EXT, NOW, TZ, _seed
from .test_admin_analysis import client_for, dev_app
from .test_data_tools import ADMIN, READER, call, server

FOUND = NOW - timedelta(days=2)
MARKS = {"stale", "last_confirmed_at"}
WARNING = "Part of the last analysis unexpectedly found nothing, so something may be missing."
# Every module that reads the stored findings. A new one has to show the marks: add it here
# together with its test.
READERS = {
    "hacore/correlations.py",  # writes them
    "hacore/findings.py",  # the weekly snapshot
    "hacore/migrations/lake.py",
    "xomtra_mcp/admin/analysis.py",  # the Overview and its list of findings
    "xomtra_mcp/data.py",  # the views and get_findings, get_brief, get_weekly_summary
    "xomtra_mcp/freshness.py",  # the age of the analysis: from the run record
}


@pytest.fixture(scope="module")
def kept_paths(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    """The lake of conftest whose correlations were kept by the last run."""
    base = tmp_path_factory.mktemp("kept")
    paths = str(base / "c.ducklake"), str(base / "data") + "/"
    _seed(*paths)
    con = connect_local(*paths, extension_dir=EXT)
    try:
        for table in ("finding", "finding_weekly"):
            con.execute(
                f"UPDATE lake.catalog.{table} SET stale = TRUE, last_confirmed_at = ? "
                "WHERE finding_type = 'correlation'",
                [FOUND],
            )
    finally:
        con.close()
    return paths


@pytest.fixture
def kept(kept_paths: tuple[str, str]) -> Iterator[DataAccess]:
    access = DataAccess.local(*kept_paths, extension_dir=EXT, timezone=TZ)
    try:
        yield access
    finally:
        access.close()


def test_every_reader_of_the_findings_is_known() -> None:
    reads = re.compile(r"catalog[._]finding|\{FINDING\}|\"finding_weekly\"")
    found = set()
    for package in (hacore, xomtra_mcp):
        root = Path(str(package.__file__)).parent
        for path in root.rglob("*.py"):
            code = re.sub(r'""".*?"""|#[^\n]*', "", path.read_text(), flags=re.DOTALL)
            if reads.search(code):
                found.add(f"{root.name}/{path.relative_to(root).as_posix()}")
    assert found == READERS


async def test_get_findings(kept: DataAccess, data: DataAccess) -> None:
    result = await call(server(kept, READER), "get_findings")
    by_id = {f["finding_id"]: f for f in result["findings"]}
    assert by_id["f1"]["stale"] is True
    assert datetime.fromisoformat(by_id["f1"]["last_confirmed_at"]).astimezone(UTC) == FOUND
    assert not MARKS & set(by_id["a1"])
    assert "not from the last analysis" in result["stale_note"]
    current = await call(server(data, READER), "get_findings")
    assert "stale_note" not in current
    assert not any(MARKS & set(f) for f in current["findings"])


async def test_get_weekly_summary(kept: DataAccess, data: DataAccess) -> None:
    assert "stale_note" in await call(server(kept, READER), "get_weekly_summary")
    assert "stale_note" not in await call(server(data, READER), "get_weekly_summary")


async def test_views(kept: DataAccess) -> None:
    for view in ("catalog_finding", "catalog_finding_weekly"):
        sql = f"SELECT DISTINCT stale FROM {view} WHERE finding_type = 'correlation'"
        assert (await call(server(kept, READER), "query_sql", sql=sql))["rows"] == [{"stale": True}]


async def test_get_brief(kept: DataAccess, data: DataAccess) -> None:
    assert WARNING in (await call(server(kept, READER), "get_brief"))["sentences"]
    assert WARNING not in (await call(server(data, READER), "get_brief"))["sentences"]


def test_the_brief_stays_short_with_every_warning() -> None:
    out = compose(
        [{"finding_type": "anomaly", "score": 2.0, "entity_name": "Energie"}] * 3,
        {"anomaly": 3},
        period="day",
        last_run=NOW - timedelta(days=3),
        now=NOW,
        kept=True,
        states_age=timedelta(hours=5),
        states_unknown=True,
    )
    assert WARNING in out
    assert len(out) == MAX_SENTENCES
    assert out[0] == "In the last day the analysis found 3 unusual readings."


async def test_admin_list(kept: DataAccess, data: DataAccess) -> None:
    text = "are not from the last analysis"
    async with client_for(dev_app(kept, MemorySettingsStore(), MemoryAuditSink())) as client:
        page = (await client.get("/admin/?type=correlation")).text
        assert text in page
        assert text not in (await client.get("/admin/?type=anomaly")).text
    async with client_for(dev_app(data, MemorySettingsStore(), MemoryAuditSink())) as client:
        assert text not in (await client.get("/admin/?type=correlation")).text


async def test_kept_findings_do_not_change_the_age_of_the_analysis(
    kept: DataAccess, data: DataAccess
) -> None:
    """The analysis did run: its age comes from the run record, not from the findings."""
    parts = [
        (await call(server(d, ADMIN), "server_info"))["data_freshness"]["parts"]["analysis"]
        for d in (kept, data)
    ]
    assert parts[0] == parts[1]
