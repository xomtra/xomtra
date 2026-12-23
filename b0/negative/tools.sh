#!/bin/bash
# Python with the versions of the trial and the clients of these tests.
set -euo pipefail
uv venv --no-config -q -p 3.13 /tmp/v20
uv pip install --no-config -q -p /tmp/v20 duckdb==2.0.1 'psycopg[binary]' boto3 pytest
/tmp/v20/bin/python -c "
import duckdb
con = duckdb.connect()
for name in ('httpfs', 'postgres_scanner', 'ducklake'):
    con.install_extension(name)
    con.load_extension(name)
print(duckdb.__version__, con.execute('SELECT extension_name, extension_version FROM duckdb_extensions() WHERE loaded').fetchall())"
uv pip freeze -p /tmp/v20
psql --version || (sudo apt-get update -q && sudo apt-get install -y -q postgresql-client)
