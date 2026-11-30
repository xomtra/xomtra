"""Independent negative tests of ADR 107 point 2: the MCP server reads the lake as
``ducklake_reader`` (SELECT on the DuckLake catalog only) with a read-only S3 identity.

Written by another session than the code (ADR 104 point 3). Three kinds of tests:

- static, run everywhere: the files and the environment of MCP hold no writer secret;
- Postgres (``XOMTRA_TEST_PG_DSN``, a superuser, as in CI): the role, run through the
  real ``ensure-databases.sh``, cannot leave the catalog database or write anything, and
  its grants survive the add-on's restore without a lake;
- SeaweedFS in Docker (``XOMTRA_TEST_SEAWEEDFS=1`` and a Docker daemon; off by default):
  the server started by the real ``start.sh``, reached from another container of the
  same network as MCP in compose.

Open findings are strict xfail with their severity; when one is fixed the test passes,
fails as XPASS and the marker goes in the same pull request.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

from hacore import secretstore as ss

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "deploy/compose/compose.yaml"
ENSURE = ROOT / "deploy/compose/postgres/ensure-databases.sh"
START_SH = ROOT / "deploy/compose/seaweedfs/start.sh"
ADDON_MCP_RUN = ROOT / "addon/xomtra/rootfs/etc/s6-overlay/s6-rc.d/mcp/run"

# Master keys only writers may hold (ADR 107 point 2) besides the earlier ones.
WRITER_KEYS = {"DUCKLAKE_PG_PASSWORD", "S3_ACCESS_KEY", "S3_SECRET_KEY", "POSTGRES_PASSWORD"}
READER_KEYS = {"DUCKLAKE_READER_PG_PASSWORD", "S3_READ_ACCESS_KEY", "S3_READ_SECRET_KEY"}

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
pg = pytest.mark.skipif(
    not DSN or shutil.which("psql") is None,
    reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser) and psql",
)


# ---- static: what MCP holds ------------------------------------------------------------


def _master() -> dict[str, str]:
    return {k: f"value-of-{k.lower()}" for k in ss.KEYS}


def test_mcp_file_of_compose_holds_only_reader_credentials(tmp_path: Path) -> None:
    master = _master()
    ss.init(tmp_path, env=master, detected=None)
    mcp = ss.parse((tmp_path / "mcp.env").read_text())
    assert not {master[k] for k in WRITER_KEYS} & set(mcp.values()), mcp
    assert {master[k] for k in READER_KEYS} <= set(mcp.values()), mcp


def test_mcp_file_of_the_addon_holds_no_writer_credential(tmp_path: Path) -> None:
    master = _master()
    (tmp_path / "secrets.env").write_text(ss.render(master))
    ss.addon(tmp_path / "secrets.env", tmp_path / "run")
    mcp = ss.parse((tmp_path / "run/mcp.env").read_text())
    assert not {master[k] for k in WRITER_KEYS} & set(mcp.values()), mcp
    assert mcp["XOMTRA_LAKE_PG_PASSWORD"] == master["DUCKLAKE_READER_PG_PASSWORD"]


def test_admin_keeps_the_writer_and_mcp_is_the_only_reader() -> None:
    """The reader secrets go to MCP (and to who creates them), to no other service."""
    holders = {
        c.name
        for c in ss.CONSUMERS
        if {"DUCKLAKE_READER_PG_PASSWORD", "S3_READ_SECRET_KEY"} & set(c.values.values())
    }
    assert holders == {"mcp", "postgres-init", "seaweedfs"}
    admin = next(c for c in ss.CONSUMERS if c.name == "admin")
    assert admin.values["XOMTRA_LAKE_PG_PASSWORD"] == "DUCKLAKE_PG_PASSWORD"


def _compose_mcp_env() -> dict[str, Any]:
    service: dict[str, Any] = yaml.safe_load(COMPOSE.read_text())["services"]["mcp"]
    env = service.get("environment") or {}
    assert isinstance(env, dict), "environment of mcp as a list: update this test"
    return env


def test_compose_mcp_environment_names_the_reader_and_no_writer_secret() -> None:
    env = _compose_mcp_env()
    assert env["XOMTRA_LAKE_PG_USER"] == "ducklake_reader"
    text = " ".join(f"{k}={v}" for k, v in env.items())
    for forbidden in ("PASSWORD", "S3_ACCESS_KEY", "S3_SECRET_KEY", "DUCKLAKE_PG_USER"):
        names = re.findall(r"\b\w*" + forbidden + r"\w*", text)
        allowed = {"XOMTRA_LAKE_PG_USER"}
        assert not set(names) - allowed, names


def test_addon_mcp_takes_the_reader_after_the_common_environment() -> None:
    """xomtra-env sets the owner (ducklake) for every service; MCP must override it later."""
    run = ADDON_MCP_RUN.read_text()
    assert run.index(". /usr/local/bin/xomtra-env") < run.index(
        "XOMTRA_LAKE_PG_USER=ducklake_reader"
    )
    assert run.count("XOMTRA_LAKE_PG_USER=") == 1


def test_seaweedfs_internals_listen_on_its_loopback_only() -> None:
    """Master, volume server and filer have no authentication (finding N175-1 of the
    negative tests, P1 of the review): only S3 may face the backend network of MCP."""
    text = START_SH.read_text()
    assert re.search(r"^\s*-ip\.bind=127\.0\.0\.1 ", text, re.M), "internals not on loopback"
    assert "-s3.ip.bind=0.0.0.0" in text
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    # A client on the loopback of seaweedfs is "local": full admin over master, filer and
    # the identities. Only the one-shot bucket creation may share that namespace.
    sharing = {
        name for name, svc in services.items() if svc.get("network_mode") == "service:seaweedfs"
    }
    assert sharing == {"seaweedfs-init"}, sharing
    assert "pid" not in services["seaweedfs-init"]
    for name, service in services.items():  # nothing else reaches the master by name
        if name not in {"seaweedfs", "seaweedfs-init"}:
            assert "seaweedfs:9333" not in yaml.safe_dump(service), name


# The config marker of the seaweedfs service and the start.sh it stands for. start.sh is
# a bind mount, so compose recreates the container on `up -d` only when the marker
# changes: a new identity or listener without a new marker keeps the old s3.json (shown
# by hand with `docker compose up -d` from 0.12.1, 2026-11-30). When start.sh changes,
# raise XOMTRA_SEAWEEDFS_CONFIG and add its hash here.
SEAWEEDFS_CONFIGS = {
    "2": "00c627311ee869ce3a849df5503510367208f2b09b61fb4209f66aa52ee31a6e",
}


def test_seaweedfs_config_marker_follows_start_sh() -> None:
    import hashlib

    env = yaml.safe_load(COMPOSE.read_text())["services"]["seaweedfs"].get("environment") or {}
    marker = str(env.get("XOMTRA_SEAWEEDFS_CONFIG"))
    digest = hashlib.sha256(START_SH.read_bytes()).hexdigest()
    assert SEAWEEDFS_CONFIGS.get(marker) == digest, (
        "start.sh changed: raise XOMTRA_SEAWEEDFS_CONFIG in compose.yaml so that "
        "`docker compose up -d` recreates seaweedfs, and record the hash in this test"
    )


# ---- Postgres: the role -----------------------------------------------------------------


@pytest.fixture
def cluster() -> Iterator[dict[str, str]]:
    """Roles and databases of their own, made by the real ensure-databases.sh."""
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    s = f"n{uuid.uuid4().hex[:8]}"
    n = {
        "lake": f"{s}_lake",
        "owner": f"{s}_owner",
        "reader": f"{s}_reader",
        "ops": f"{s}_ops",
        "dagster": f"{s}_dagster",
        "sqlmesh": f"{s}_sqlmesh",
        "opsdb": f"{s}_opsdb",
        "audit": f"{s}_audit",
        "audit_user": f"{s}_au",
        "audit_admin": f"{s}_aa",
    }
    _ensure(n)
    yield n
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for db in (n["lake"], n["dagster"], n["sqlmesh"], n["opsdb"], n["audit"]):
            cur.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        for role in (n["reader"], n["owner"], n["ops"], n["audit_user"], n["audit_admin"]):
            cur.execute(f'DROP ROLE IF EXISTS "{role}"')
    admin.close()


def _ensure(n: dict[str, str]) -> None:
    assert DSN
    url = urlsplit(DSN)
    env = {
        **os.environ,
        "PGHOST": url.hostname or "127.0.0.1",
        "PGPORT": str(url.port or 5432),
        "PGPASSWORD": url.password or "",
        "DUCKLAKE_DB": n["lake"],
        "DUCKLAKE_USER": n["owner"],
        "DUCKLAKE_PASSWORD": "owner-pw",
        "DUCKLAKE_READER_USER": n["reader"],
        "DUCKLAKE_READER_PASSWORD": "reader-pw",
        "OPS_USER": n["ops"],
        "OPS_PASSWORD": "ops-pw",
        "DAGSTER_DB": n["dagster"],
        "SQLMESH_DB": n["sqlmesh"],
        "OPS_DB": n["opsdb"],
        "AUDIT_DB": n["audit"],
        "AUDIT_USER": n["audit_user"],
        "AUDIT_PASSWORD": "audit-pw",
        "AUDIT_ADMIN_USER": n["audit_admin"],
        "AUDIT_ADMIN_PASSWORD": "audit-admin-pw",
    }
    subprocess.run(["sh", str(ENSURE)], env=env, check=True, capture_output=True)  # noqa: S603, S607


def _connect(role: str, password: str, db: str) -> Any:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    url = urlsplit(DSN)
    con = psycopg2.connect(
        host=url.hostname, port=url.port or 5432, user=role, password=password, dbname=db
    )
    con.autocommit = True
    return con


def _owner_creates_catalog(n: dict[str, str]) -> None:
    owner = _connect(n["owner"], "owner-pw", n["lake"])
    with owner.cursor() as cur:
        cur.execute("CREATE TABLE ducklake_data_file (id int)")
        cur.execute("INSERT INTO ducklake_data_file VALUES (1)")
    owner.close()


def _reader_reads_but_cannot_write(n: dict[str, str]) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    reader = _connect(n["reader"], "reader-pw", n["lake"])
    with reader.cursor() as cur:
        cur.execute("SELECT id FROM ducklake_data_file")
        assert cur.fetchall() == [(1,)]
        with pytest.raises(psycopg2.Error, match="permission denied"):
            cur.execute("DELETE FROM ducklake_data_file")
    reader.close()


@pg
def test_reader_cannot_become_the_owner_or_grant_itself_more(cluster: dict[str, str]) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    n = cluster
    _owner_creates_catalog(n)
    reader = _connect(n["reader"], "reader-pw", n["lake"])
    with reader.cursor() as cur:
        for sql in (
            f'SET ROLE "{n["owner"]}"',
            f'SET SESSION AUTHORIZATION "{n["owner"]}"',
            "CREATE TEMP TABLE t (i int)",
            "CREATE SCHEMA evil",
            "CREATE TABLE public.evil (i int)",
            "BEGIN; LOCK TABLE ducklake_data_file IN ACCESS EXCLUSIVE MODE; COMMIT",
            "SELECT pg_read_file('/etc/hostname')",
            "COPY ducklake_data_file TO PROGRAM 'true'",
        ):
            with pytest.raises(psycopg2.Error, match=r"permission denied|must be|not allowed"):
                cur.execute(sql)
            cur.execute("ROLLBACK")  # leaves the transaction the LOCK opened (a no-op else)
        # GRANT only warns ("no privileges were granted"): the right must stay absent.
        cur.execute(f'GRANT INSERT ON ducklake_data_file TO "{n["reader"]}"')
        cur.execute("SELECT has_table_privilege('ducklake_data_file', 'INSERT')")
        assert cur.fetchone() == (False,)
    reader.close()
    # The owner's password does not open the reader, and the reader's not the owner.
    with pytest.raises(psycopg2.OperationalError, match="password authentication failed"):
        _connect(n["owner"], "reader-pw", n["lake"])


@pg
@pytest.mark.parametrize("db", ["audit", "opsdb", "dagster", "sqlmesh"])
def test_reader_cannot_connect_to_the_databases_of_xomtra(cluster: dict[str, str], db: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    with pytest.raises(psycopg2.OperationalError, match="permission denied"):
        _connect(cluster["reader"], "reader-pw", cluster[db])


@pg
@pytest.mark.parametrize("db", ["postgres", "template1"])
def test_reader_cannot_connect_to_the_system_databases(cluster: dict[str, str], db: str) -> None:
    """PUBLIC had CONNECT there (TEMP tables and large objects; fixed in #175). The
    default is put back first, so the test shows that ensure-databases revokes it."""
    admin = _connect_admin("postgres")
    with admin.cursor() as cur:
        cur.execute(f'GRANT CONNECT ON DATABASE "{db}" TO PUBLIC')
    admin.close()
    _ensure(cluster)
    psycopg2 = pytest.importorskip("psycopg2")
    with pytest.raises(psycopg2.OperationalError, match="permission denied"):
        _connect(cluster["reader"], "reader-pw", db).close()


@pg
@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="finding N175-2 (low): any role may create large objects; the reader writes "
    "into pg_largeobject of the catalog database (lo_from_bytea, lo_creat)",
)
def test_reader_cannot_store_large_objects_in_the_catalog(cluster: dict[str, str]) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    reader = _connect(cluster["reader"], "reader-pw", cluster["lake"])
    try:
        with reader.cursor() as cur, pytest.raises(psycopg2.Error, match="permission denied"):
            cur.execute("SELECT lo_from_bytea(0, 'x'::bytea)")
    finally:
        reader.close()
        admin = _connect_admin(cluster["lake"])
        with admin.cursor() as cur:
            cur.execute("SELECT lo_unlink(oid) FROM pg_largeobject_metadata")
        admin.close()


def _connect_admin(db: str) -> Any:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    url = urlsplit(DSN)
    con = psycopg2.connect(
        host=url.hostname,
        port=url.port or 5432,
        user=url.username,
        password=url.password,
        dbname=db,
    )
    con.autocommit = True
    return con


@pg
def test_grants_survive_the_addon_restore_without_a_lake(cluster: dict[str, str]) -> None:
    """init-databases drops the catalog database after a restore without the lake and runs
    ensure-databases again; the new catalog is created by the owner afterwards."""
    n = cluster
    _owner_creates_catalog(n)
    admin = _connect_admin("postgres")
    with admin.cursor() as cur:
        cur.execute(f'DROP DATABASE "{n["lake"]}" WITH (FORCE)')
    admin.close()
    _ensure(n)
    _owner_creates_catalog(n)
    _reader_reads_but_cannot_write(n)


@pg
def test_grants_survive_a_table_the_owner_recreates(cluster: dict[str, str]) -> None:
    """A wipe or a newer DuckLake may drop and create catalog tables as the owner."""
    n = cluster
    _owner_creates_catalog(n)
    owner = _connect(n["owner"], "owner-pw", n["lake"])
    with owner.cursor() as cur:
        cur.execute("DROP TABLE ducklake_data_file")
    owner.close()
    _owner_creates_catalog(n)
    _reader_reads_but_cannot_write(n)


@pg
def test_reader_password_is_reset_on_every_start(cluster: dict[str, str]) -> None:
    """The reader may change its own password (Postgres allows it); the next start puts the
    one of mcp.env back, so a compromised MCP cannot lock a fixed one in."""
    n = cluster
    reader = _connect(n["reader"], "reader-pw", n["lake"])
    with reader.cursor() as cur:
        cur.execute(f"ALTER ROLE \"{n['reader']}\" PASSWORD 'attacker'")
    reader.close()
    _ensure(n)
    _connect(n["reader"], "reader-pw", n["lake"]).close()


# ---- SeaweedFS: the backend network ---------------------------------------------------

docker = pytest.mark.skipif(
    os.environ.get("XOMTRA_TEST_SEAWEEDFS") != "1" or shutil.which("docker") is None,
    reason="needs XOMTRA_TEST_SEAWEEDFS=1 and a Docker daemon (pulls the SeaweedFS image)",
)


def _seaweedfs_image() -> str:
    image = yaml.safe_load(COMPOSE.read_text())["services"]["seaweedfs"]["image"]
    return str(image)


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed test command
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=check,
    )


@pytest.fixture
def seaweedfs() -> Iterator[tuple[str, str]]:
    """SeaweedFS started by the real start.sh on a network of its own -> (network, image)."""
    name = f"xomtra-neg-{uuid.uuid4().hex[:8]}"
    image = _seaweedfs_image()
    _docker("network", "create", name)
    try:
        _docker(
            "run", "-d", "--name", name, "--network", name, "--network-alias", "seaweedfs",
            "-e", "S3_ACCESS_KEY=writer", "-e", "S3_SECRET_KEY=writer-secret",
            "-e", "S3_READ_ACCESS_KEY=reader", "-e", "S3_READ_SECRET_KEY=reader-secret",
            "-v", f"{START_SH}:/start.sh:ro", "--entrypoint", "/bin/sh", image, "/start.sh",
        )  # fmt: skip
        for _ in range(60):
            ready = _docker(
                "exec", name, "wget", "-q", "-O", "/dev/null",
                "http://127.0.0.1:8333/healthz", check=False,
            )  # fmt: skip
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            pytest.fail("SeaweedFS did not start")
        yield name, image
    finally:
        _docker("rm", "-f", name, check=False)
        _docker("network", "rm", name, check=False)


GRPCURL = "fullstorydev/grpcurl:v1.9.3"
# Listeners of `weed server` without authentication: master, volume server, filer (HTTP
# and gRPC). From the backend network (MCP) none may answer.
INTERNAL_PORTS = (9333, 19333, 8080, 18080, 8888, 18888)


def _from_backend(network: str, image: str, script: str) -> str:
    """stdout of a shell in a container of the backend network (curl may exit non-zero
    when nothing answers; the codes it printed are the result)."""
    return _docker(
        "run", "--rm", "--network", network, "--entrypoint", "sh", image, "-c", script,
        check=False,
    ).stdout  # fmt: skip


@docker
def test_seaweedfs_internals_are_closed_to_the_backend(seaweedfs: tuple[str, str]) -> None:
    network, image = seaweedfs
    probes = " ".join(
        f"curl -s -o /dev/null -m 3 -w '{port}:%{{http_code}} ' http://seaweedfs:{port}/;"
        for port in INTERNAL_PORTS
    )
    codes = dict(item.split(":") for item in _from_backend(network, image, probes).split())
    assert codes == {str(p): "000" for p in INTERNAL_PORTS}, codes  # 000: no connection
    put = _from_backend(
        network,
        image,
        "echo forged > /tmp/f; curl -s -o /dev/null -m 3 -w '%{http_code}' -F file=@/tmp/f "
        "http://seaweedfs:8888/buckets/xomtra/main/planted.parquet",
    )
    assert put == "000", f"filer took a write: {put}"


# Listeners of seaweedfs outside its loopback: S3 and its gRPC are needed; Iceberg REST
# and Lance come with S3 in 4.54 and are not used by xomtra.
NEEDED_LISTENERS = {8333, 18333}
TOLERATED_LISTENERS = {8181, 9101}


def _outside_listeners(container: str) -> set[int]:
    """TCP ports seaweedfs listens on other than its loopback (a scan of every port,
    not a list of the known ones)."""
    out = _docker("exec", container, "netstat", "-tln").stdout
    ports = set()
    for line in out.splitlines():
        fields = line.split()
        if len(fields) > 3 and fields[0].startswith("tcp"):
            address, _, port = fields[3].rpartition(":")
            if not address.startswith("127.") and address not in {"::1", "[::1]"}:
                ports.add(int(port))
    return ports


@docker
def test_seaweedfs_listens_outside_its_loopback_only_on_s3(seaweedfs: tuple[str, str]) -> None:
    container, _ = seaweedfs
    ports = _outside_listeners(container)  # Docker DNS (127.0.0.11) is loopback
    assert ports <= NEEDED_LISTENERS | TOLERATED_LISTENERS, sorted(ports)
    assert ports >= NEEDED_LISTENERS, sorted(ports)


@docker
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="finding N175-3 (low): Iceberg REST (8181) and Lance (9101) listen on the "
    "backend network although xomtra does not use them (they refuse without keys); "
    "-s3.port.iceberg=0 -s3.port.lance=0 would close them",
)
def test_seaweedfs_listens_only_where_xomtra_needs_it(seaweedfs: tuple[str, str]) -> None:
    container, _ = seaweedfs
    ports = _outside_listeners(container)
    assert ports == NEEDED_LISTENERS, sorted(ports)


@docker
def test_seaweedfs_iceberg_and_lance_refuse_without_keys(seaweedfs: tuple[str, str]) -> None:
    """Iceberg REST (8181) and Lance (9101) listen with S3 in 4.54."""
    network, image = seaweedfs
    script = (
        "curl -s -o /dev/null -m 3 -w '%{http_code} ' http://seaweedfs:8181/v1/namespaces; "
        "curl -s -o /dev/null -m 3 -w '%{http_code} ' -X POST "
        "-H 'content-type: application/json' -d '{\"namespace\":[\"evil\"]}' "
        "http://seaweedfs:8181/v1/xomtra/namespaces; "
        "curl -s -o /dev/null -m 3 -w '%{http_code}' 'http://seaweedfs:9101/v1/namespace/$/list'"
    )
    codes = _from_backend(network, image, script).split()
    assert all(c in {"401", "403", "000"} for c in codes), codes


@docker
@pytest.mark.parametrize(
    ("method", "body"),
    [
        (
            "messaging_pb.SeaweedS3IamCache/PutIdentity",
            '{"identity":{"name":"evil","credentials":[{"accessKey":"evil","secretKey":"evil"}],'
            '"actions":["Admin","Read","Write","List"]}}',
        ),
        ("messaging_pb.SeaweedS3IamCache/RemoveIdentity", '{"username":"xomtra"}'),
        (
            "s3_lifecycle_pb.SeaweedS3LifecycleInternal/LifecycleDelete",
            '{"bucket":"xomtra","object_path":"main/part-0.parquet","action_kind":"EXPIRATION_DAYS"}',
        ),
    ],
)
def test_seaweedfs_s3_grpc_refuses_admin_calls_from_the_backend(
    seaweedfs: tuple[str, str], method: str, body: str
) -> None:
    """The S3 gateway's gRPC (18333) faces the backend with S3: its identity cache and
    lifecycle deletes must refuse a client that is not local."""
    network, _ = seaweedfs
    run = _docker(
        "run", "--rm", "--network", network, GRPCURL, "-plaintext", "-max-time", "5",
        "-d", body, "seaweedfs:18333", method, check=False,
    )  # fmt: skip
    out = run.stdout + run.stderr
    assert run.returncode != 0, out
    assert "Unauthenticated" in out or "PermissionDenied" in out, out
