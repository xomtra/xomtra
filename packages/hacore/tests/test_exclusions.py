import ast
from pathlib import Path

import duckdb
import pytest

from hacore import exclusions


def test_labelled_by_entity_or_device() -> None:
    devices = [{"id": "d1", "labels": ["xomtra_no_ingest"]}, {"id": "d2", "labels": None}]
    entities = [
        {"entity_id": "sensor.a", "device_id": "d1"},
        {"entity_id": "sensor.b", "device_id": "d2", "labels": ["xomtra_no_analysis"]},
        {"entity_id": "sensor.c", "device_id": None, "labels": ["other"]},
        {"entity_id": "sensor.d"},
    ]
    assert exclusions.labelled(entities, devices, {exclusions.NO_INGEST}) == {"sensor.a"}
    assert exclusions.labelled(
        entities, devices, {exclusions.NO_INGEST, exclusions.NO_ANALYSIS}
    ) == {"sensor.a", "sensor.b"}


def test_labels() -> None:
    labels = exclusions.ExclusionLabels(no_ingest="private", no_analysis="private")
    assert labels.analysis == ["private"]
    assert exclusions.DEFAULT_LABELS.analysis == [exclusions.NO_ANALYSIS, exclusions.NO_INGEST]
    with pytest.raises(ValueError, match="empty"):
        exclusions.ExclusionLabels(no_ingest="")


def test_load_no_analysis_custom_labels() -> None:
    con = duckdb.connect()
    con.execute("ATTACH ':memory:' AS lake")
    con.execute("CREATE SCHEMA lake.silver")
    con.execute("CREATE TABLE lake.silver.entities (entity_id VARCHAR, label_ids VARCHAR[])")
    con.execute(
        "INSERT INTO lake.silver.entities VALUES ('sensor.a', ['skip_me']), "
        "('sensor.b', ['hidden']), ('sensor.c', ['xomtra_no_analysis']), ('sensor.d', NULL)"
    )
    assert exclusions.load_no_analysis(con) == {"sensor.c"}
    custom = exclusions.ExclusionLabels(no_ingest="hidden", no_analysis="skip_me")
    assert exclusions.load_no_analysis(con, labels=custom) == {"sensor.a", "sensor.b"}


#: Functions of the runtime code that store states or statistics of entities. Each leaves
#: out the entities labelled ``xomtra_no_ingest``.
WRITERS = {
    ("packages/hacore/src/hacore/ingest.py", "backfill_history"),
    ("packages/hacore/src/hacore/ingest.py", "sync_statistics"),
    ("packages/hacore/src/hacore/stream.py", "_flush"),
}


def test_writers_of_states_and_statistics_are_pinned() -> None:
    """A new writer fails here: it must leave out the labelled entities too."""
    writers = {
        "write_states",
        "insert_states_from_stage",
        "write_statistics",
        "stage_statistics",
        "insert_statistics_from_stage",
    }
    repo = Path(__file__).parents[3]
    sources = [*repo.glob("packages/*/src/**/*.py"), *repo.glob("services/*/src/**/*.py")]
    assert len(sources) > 50
    found = set()
    for path in sources:
        if path.name == "bronze.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and any(
                (isinstance(n, ast.Attribute) and n.attr in writers)
                or (isinstance(n, ast.Name) and n.id in writers)
                for n in ast.walk(node)
            ):
                found.add((path.relative_to(repo).as_posix(), node.name))
    assert found == WRITERS
