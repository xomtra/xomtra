"""A small stand to test the tests with: not the stand of the B0 trial, and no evidence for it.

Starts PostgreSQL and SeaweedFS as plain processes from binaries that are already on the
machine, fills them with synthetic rows and writes the description that stand.py reads.

    python devstand.py up DIR --pg-bin DIR --weed FILE [--layout schema|database] [--twin]
    python devstand.py down DIR
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

import boto3
import psycopg
from botocore.exceptions import BotoCoreError, ClientError

BUCKET = "lake"
# code of the set -> scopes. The codes are neutral on purpose: a role can see them.
SETS = {
    "k01": ["backup-a"],
    "k02": ["backup-b"],
    "k03": ["cmdb"],
    "k04": ["backup-a", "cmdb"],
    "k05": ["backup-b", "cmdb"],
}
ROLES = {
    "r_backup": ["k01"],
    "r_cmdb": ["k03"],
    "r_recon": ["k01", "k03", "k04"],
}
ADMIN_KEY, ADMIN_SECRET = "adminkey", "adminsecret-synthetic"
PG_PASSWORD = "admin-synthetic"


def mark(code: str) -> str:
    """The value every row of a set carries, so that a foreign row gives itself away."""
    return "mark-" + "+".join(SETS[code])


def free_port() -> int:
    # SeaweedFS puts gRPC on the port + 10000, so the port must stay well below 55535.
    for port in random.sample(range(20000, 30000), 50):
        with socket.socket() as probe, contextlib.suppress(OSError):
            probe.bind(("127.0.0.1", port))
            return port
    raise SystemExit("no free port")


def wait(check: object, what: str, seconds: float = 40) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            check()  # type: ignore[operator]
        except (OSError, psycopg.Error, BotoCoreError, ClientError):
            time.sleep(0.2)
        else:
            return
    raise SystemExit(f"{what} did not start")


def describe(ports: dict[str, int], layout: str) -> dict:
    return {
        "postgres": {
            "host": "127.0.0.1",
            "port": ports["pg"],
            "admin_user": "postgres",
            "admin_password": PG_PASSWORD,
        },
        "s3": {
            "endpoint": f"127.0.0.1:{ports['s3']}",
            "bucket": BUCKET,
            "region": "us-east-1",
            "admin_key": ADMIN_KEY,
            "admin_secret": ADMIN_SECRET,
        },
        "sets": {
            code: {
                "scopes": scopes,
                "database": code if layout == "database" else "lake",
                "schema": "lake" if layout == "database" else code,
                "data_path": f"s3://{BUCKET}/{code}/",
                "mark": mark(code),
            }
            for code, scopes in SETS.items()
        },
        "roles": {
            role: {
                "pg_user": role,
                "pg_password": f"{role}-pg-synthetic",
                "s3_key": f"{role}-key",
                "s3_secret": f"{role}-s3-synthetic",
                "sets": codes,
            }
            for role, codes in ROLES.items()
        },
        "closed_ports": [],
        "session": "devsession:open_session",
    }


def start_postgres(root: Path, pg_bin: Path, port: int) -> int:
    data = root / "pg"
    data.mkdir()
    password = root / "pg-password"
    password.write_text(PG_PASSWORD)
    prefix: list[str] = []
    if os.geteuid() == 0:  # PostgreSQL refuses to run as root
        shutil.chown(data, "nobody", "nogroup")
        password.chmod(0o644)
        prefix = ["setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups"]
    subprocess.run(
        [*prefix, pg_bin / "initdb", "-D", data, "-U", "postgres", "-A", "scram-sha-256",
         "--pwfile", password, "--locale=C.UTF-8", "-E", "UTF8"],
        check=True, stdout=subprocess.DEVNULL,
    )  # fmt: skip
    with (root / "pg.log").open("w") as log:
        process = subprocess.Popen(
            [*prefix, pg_bin / "postgres", "-D", data, "-p", str(port), "-k", "",
             "-c", "listen_addresses=127.0.0.1", "-c", "autovacuum=off", "-c", "fsync=off"],
            stdout=log, stderr=log, start_new_session=True,
        )  # fmt: skip
    return process.pid


def start_seaweed(root: Path, weed: Path, ports: dict[str, int], stand: dict) -> int:
    identities = [
        {
            "name": "admin",
            "credentials": [{"accessKey": ADMIN_KEY, "secretKey": ADMIN_SECRET}],
            "actions": ["Admin", "Read", "Write", "List", "Tagging"],
        }
    ]
    for name, role in stand["roles"].items():
        identities.append(
            {
                "name": name,
                "credentials": [{"accessKey": role["s3_key"], "secretKey": role["s3_secret"]}],
                "actions": [f"Read:{BUCKET}/{code}/*" for code in role["sets"]],
            }
        )
    config = root / "s3.json"
    config.write_text(json.dumps({"identities": identities}))
    (root / "weed").mkdir()
    with (root / "weed.log").open("w") as log:
        process = subprocess.Popen(
            [weed, "server", f"-dir={root / 'weed'}", "-ip=127.0.0.1", "-ip.bind=127.0.0.1",
             f"-master.port={ports['master']}", f"-volume.port={ports['volume']}",
             f"-filer.port={ports['filer']}", "-volume.max=0", "-master.volumeSizeLimitMB=64",
             "-s3", f"-s3.port={ports['s3']}", f"-s3.config={config}",
             "-s3.port.iceberg=0", "-s3.port.lance=0"],
            stdout=log, stderr=log, start_new_session=True,
        )  # fmt: skip
    return process.pid


def fill(stand: dict, twin: bool) -> None:
    """Rows of every set. The twin differs only in sets that r_backup may not read."""
    import devsession

    postgres = stand["postgres"]
    with psycopg.connect(
        host=postgres["host"], port=postgres["port"], user="postgres",
        password=PG_PASSWORD, dbname="postgres", autocommit=True,
    ) as admin:  # fmt: skip
        for database in sorted({entry["database"] for entry in stand["sets"].values()}):
            admin.execute(f"CREATE DATABASE {database}")
            admin.execute(f"REVOKE ALL ON DATABASE {database} FROM PUBLIC")
        for role in stand["roles"].values():
            admin.execute(f"CREATE ROLE {role['pg_user']} LOGIN PASSWORD '{role['pg_password']}'")
        for database in ("postgres", "template1"):
            admin.execute(f"REVOKE CONNECT ON DATABASE {database} FROM PUBLIC")
    for number, (code, entry) in enumerate(stand["sets"].items()):
        foreign = code not in ROLES["r_backup"]
        batches, rows = (3, 200) if not (twin and foreign) else (9, 700)
        with psycopg.connect(
            host=postgres["host"], port=postgres["port"], user="postgres",
            password=PG_PASSWORD, dbname=entry["database"], autocommit=True,
        ) as admin:  # fmt: skip
            admin.execute(f"CREATE SCHEMA {entry['schema']}")
            for (function,) in admin.execute(
                "SELECT oid::regprocedure::text FROM pg_proc WHERE proname LIKE 'lo\\_%' "
                "AND pronamespace = 'pg_catalog'::regnamespace"
            ).fetchall():
                admin.execute(f"REVOKE EXECUTE ON FUNCTION {function} FROM PUBLIC")
            lake = devsession.admin_session(stand, [code])
            lake.execute(
                f"CREATE TABLE {code}.main.job (mark VARCHAR, client VARCHAR, bytes BIGINT)"
            )
            for batch in range(batches):
                lake.execute(
                    f"INSERT INTO {code}.main.job SELECT '{entry['mark']}', "
                    f"'client-{number}-' || i, i * {batch + 1} FROM range({rows}) t(i)"
                )
            lake.close()
            for role in stand["roles"].values():
                if code in role["sets"]:
                    user, schema = role["pg_user"], entry["schema"]
                    admin.execute(f"GRANT CONNECT ON DATABASE {entry['database']} TO {user}")
                    admin.execute(f"GRANT USAGE ON SCHEMA {schema} TO {user}")
                    admin.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {user}")
            admin.execute("ANALYZE")


def up(root: Path, pg_bin: Path, weed: Path, layout: str, twin: bool) -> None:
    root.mkdir(parents=True)
    root.chmod(0o755)
    ports = {name: free_port() for name in ("pg", "s3", "filer", "master", "volume")}
    stand = describe(ports, layout)
    pids = [start_postgres(root, pg_bin, ports["pg"]), start_seaweed(root, weed, ports, stand)]
    (root / "pids").write_text("\n".join(map(str, pids)))
    wait(
        lambda: psycopg.connect(
            host="127.0.0.1", port=ports["pg"], user="postgres", password=PG_PASSWORD
        ).close(),
        "PostgreSQL",
    )
    bucket = boto3.client(
        "s3", endpoint_url=f"http://127.0.0.1:{ports['s3']}", region_name="us-east-1",
        aws_access_key_id=ADMIN_KEY, aws_secret_access_key=ADMIN_SECRET,
    )  # fmt: skip
    wait(lambda: bucket.create_bucket(Bucket=BUCKET), "SeaweedFS")
    fill(stand, twin)
    (root / "stand.json").write_text(json.dumps(stand, indent=2))
    print(root / "stand.json")


def down(root: Path) -> None:
    for pid in (root / "pids").read_text().split():
        try:
            os.killpg(int(pid), signal.SIGTERM)
        except ProcessLookupError:
            continue
    time.sleep(1)
    shutil.rmtree(root)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["up", "down"])
    parser.add_argument("root", type=Path)
    parser.add_argument("--pg-bin", type=Path)
    parser.add_argument("--weed", type=Path)
    parser.add_argument("--layout", choices=["schema", "database"], default="schema")
    parser.add_argument("--twin", action="store_true")
    args = parser.parse_args()
    if args.action == "up":
        up(args.root, args.pg_bin, args.weed, args.layout, args.twin)
    else:
        down(args.root)


if __name__ == "__main__":
    main()
