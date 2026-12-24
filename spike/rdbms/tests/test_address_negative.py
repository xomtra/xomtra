"""How the connector writes addresses: a host without a mask, everything else as it is.

Written by another session than the connector (ADR 104)."""

import pytest

from spike.common.source import SourceError
from spike.rdbms.tests.postgres import Server
from spike.rdbms.tests.test_client import server, table
from spike.synth.tests.contracts import TEXT, column

__all__ = ["server"]
SETUP = """
CREATE DOMAIN cmdb.address AS inet;
CREATE FUNCTION public.abbrev(inet) RETURNS text LANGUAGE sql AS $$ SELECT 'another one' $$;
CREATE TABLE cmdb.addresses (id bigint, a inet, d cmdb.address, t text, many inet[]);
GRANT SELECT ON cmdb.addresses TO reader;
"""
WRITTEN = [
    ("192.0.2.1", "192.0.2.1"),
    ("192.0.2.1/32", "192.0.2.1"),
    ("2001:DB8:0::1/128", "2001:db8::1"),
    ("::ffff:192.0.2.1", "::ffff:192.0.2.1"),
    ("192.0.2.0/24", "192.0.2.0/24"),
    ("2001:db8::/64", "2001:db8::/64"),
    ("0.0.0.0/0", "0.0.0.0/0"),
    ("0.0.0.0", "0.0.0.0"),
    ("::/0", "::/0"),
]


def test_addresses(server: Server) -> None:
    con = server.admin()
    with con.cursor() as cursor:
        cursor.execute(SETUP)
        for number, (given, _) in enumerate(WRITTEN):
            values = (number, given, given, given)
            cursor.execute("INSERT INTO cmdb.addresses VALUES (%s, %s, %s, %s)", values)
    con.close()
    columns = [column(name, TEXT) for name in ("a", "d", "t")]
    found = server.open().pull(table("addresses", *columns)).rows
    in_order = sorted(found, key=lambda row: int(row["id"]))
    assert [row["a"] for row in in_order] == [wanted for _, wanted in WRITTEN]
    assert [row["d"] for row in in_order] == [wanted for _, wanted in WRITTEN]
    # A text is what somebody wrote, also when it looks like an address.
    assert [row["t"] for row in in_order] == [given for given, _ in WRITTEN]
    with pytest.raises(SourceError, match="not a type"):
        server.open().pull(table("addresses", column("many", TEXT, optional=True)))
