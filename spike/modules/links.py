"""M17 and D10: which client is which CI of the CMDB, and what differs between the two.

Works on ``clients`` of the backup server and ``items`` of the CMDB, named as in
``spike/synth``. A wrong link makes false findings, so a pair is linked without a person
only when its proof is strong and nothing else fits as well (ADR 139):

====  ==========================================================  =========
rank  proof                                                       state
====  ==========================================================  =========
9     a person said so                                            linked
4     the same full name (FQDN)                                   linked
3     the same short name and address, full names do not disagree  linked
2     the same short name, or name and address with other domains  proposed
1     only the same address                                       proposed
====  ==========================================================  =========

The same short name in another domain and with another address is another server. A value
that more than ``MAX_SHARED`` rows have (a loopback address, a default name) proves nothing.

What waits for a person is not a finding: "missing in the CMDB" and "cannot be linked" are
different things.
"""

from collections.abc import Iterable

import duckdb

from spike.modules.episodes import Row, rows

MAX_SHARED = 5
SURE = 3

# A name with a dot is a full name, but not when it is an address. An address of a host can
# come with the mask of its network (192.0.2.5/24); the address of a network keeps it.
MACROS = """
CREATE OR REPLACE TEMP MACRO clean(t) AS nullif(rtrim(lower(trim(t)), '.'), '');
CREATE OR REPLACE TEMP MACRO is_address(t) AS regexp_full_match(clean(t), '[0-9.]+|.*:.*:.*');
CREATE OR REPLACE TEMP MACRO full_name(t) AS
    CASE WHEN clean(t) LIKE '%.%' AND NOT is_address(t) THEN clean(t) END;
CREATE OR REPLACE TEMP MACRO short_name(t) AS
    CASE WHEN NOT is_address(t) THEN split_part(clean(t), '.', 1) END;
CREATE OR REPLACE TEMP MACRO part(t, n) AS try_cast(split_part(t, '.', n) AS BIGINT);
CREATE OR REPLACE TEMP MACRO filled(t) AS CASE WHEN t = '' THEN '' ELSE
    array_to_string(list_transform(string_split(t, ':'), lambda g: lpad(g, 4, '0')), '') END;
CREATE OR REPLACE TEMP MACRO digits(t) AS CASE  -- all 32 of an IPv6 address
    WHEN t LIKE '%::%' THEN rpad(filled(split_part(t, '::', 1)),
        (32 - length(filled(split_part(t, '::', 2))))::INTEGER, '0')
        || filled(split_part(t, '::', 2))
    ELSE filled(t) END;
CREATE OR REPLACE TEMP MACRO is_network(host, bits) AS CASE
    WHEN host LIKE '%:%' THEN bits < 127
        AND regexp_full_match(substr(digits(host), bits // 4 + 2), '0*')
        AND (strpos('0123456789abcdef', substr(digits(host), bits // 4 + 1, 1)) - 1)
            % (1 << (4 - bits % 4)) = 0
    ELSE bits < 31 AND (part(host, 1) * 16777216 + part(host, 2) * 65536
        + part(host, 3) * 256 + part(host, 4)) % (1::BIGINT << greatest(32 - bits, 0)) = 0
    END;
CREATE OR REPLACE TEMP MACRO address(t) AS CASE
    WHEN regexp_full_match(clean(t), '[0-9]{1,3}([.][0-9]{1,3}){3}/[0-9]{1,2}'
            || '|[0-9a-f:]*:[0-9a-f:]*/[0-9]{1,3}')
        AND NOT is_network(
            split_part(clean(t), '/', 1), try_cast(split_part(clean(t), '/', 2) AS INTEGER))
    THEN split_part(clean(t), '/', 1) ELSE clean(t) END;
"""

LINKS = """
CREATE OR REPLACE TEMP TABLE links AS
WITH c AS (
    SELECT client_id, full_name(host_name) AS fqdn,
        coalesce(short_name(host_name), short_name(display_name)) AS name, address(ip) AS ip
    FROM clients
), i AS (
    SELECT ci_id, full_name(fqdn) AS fqdn,
        coalesce(short_name(fqdn), short_name(name)) AS name, address(ip) AS ip
    FROM items
), client_keys AS (
    SELECT client_id, key, value FROM c UNPIVOT (value FOR key IN (fqdn, name, ip))
    QUALIFY count(*) OVER (PARTITION BY key, value) <= $max_shared
), ci_keys AS (
    SELECT ci_id, key, value FROM i UNPIVOT (value FOR key IN (fqdn, name, ip))
    QUALIFY count(*) OVER (PARTITION BY key, value) <= $max_shared
), pairs AS (
    SELECT client_id, ci_id, list(key ORDER BY key) AS keys
    FROM client_keys JOIN ci_keys USING (key, value)
    WHERE (client_id, ci_id) NOT IN (SELECT (client_id, ci_id) FROM link_decisions)
    GROUP BY client_id, ci_id
), ranked AS (
    SELECT client_id, ci_id, keys,
        CASE
            WHEN list_contains(keys, 'fqdn') THEN 4
            WHEN keys = ['ip', 'name'] THEN if(c.fqdn <> i.fqdn, 2, 3)
            WHEN keys = ['name'] THEN if(c.fqdn <> i.fqdn, 0, 2)
            ELSE 1
        END AS rank
    FROM pairs JOIN c USING (client_id) JOIN i USING (ci_id)
    UNION ALL
    SELECT client_id, ci_id, ['person'], 9
    FROM link_decisions JOIN c USING (client_id) JOIN i USING (ci_id) WHERE same
), judged AS (
    SELECT client_id, ci_id, keys, rank,
        rank >= $sure
            AND rank = max(rank) OVER (PARTITION BY client_id)
            AND rank = max(rank) OVER (PARTITION BY ci_id)
            AND count(*) OVER (PARTITION BY client_id, rank) = 1
            AND count(*) OVER (PARTITION BY ci_id, rank) = 1 AS linked
    FROM ranked WHERE rank > 0
)
SELECT client_id, ci_id, keys, rank, if(linked, 'linked', 'proposed') AS state
FROM judged
WHERE linked
    OR (client_id NOT IN (SELECT client_id FROM judged WHERE linked)
        AND ci_id NOT IN (SELECT ci_id FROM judged WHERE linked))
"""

FINDINGS = """
SELECT 'client_without_ci' AS kind, client_id, NULL AS ci_id, NULL AS attribute
FROM clients WHERE client_id NOT IN (SELECT client_id FROM links)
UNION ALL
SELECT 'ci_without_backup', NULL, ci_id, NULL
FROM items WHERE status = 'active' AND backup_required
    AND ci_id NOT IN (SELECT ci_id FROM links)
UNION ALL
SELECT 'attribute_differs', client_id, ci_id, attribute
FROM (
    SELECT client_id, ci_id, unnest([
        if(clean(c.os) <> clean(i.os), 'os', NULL),
        if(clean(c.owner) <> clean(i.owner), 'owner', NULL),
        if(address(c.ip) <> address(i.ip), 'ip', NULL)
    ]) AS attribute
    FROM links JOIN clients c USING (client_id) JOIN items i USING (ci_id)
    WHERE state = 'linked'
) WHERE attribute IS NOT NULL
ORDER BY kind, client_id, ci_id, attribute
"""


def link(
    db: duckdb.DuckDBPyConnection, decisions: Iterable[tuple[int, str, bool]] = ()
) -> list[Row]:
    """Pairs of a client and a CI, each with the keys that agree (``links`` in ``db``).

    ``decisions`` are answers of a person: (client, CI, are they the same).
    """
    db.execute(MACROS)
    db.execute(
        "CREATE OR REPLACE TEMP TABLE link_decisions "
        "(client_id BIGINT, ci_id VARCHAR, same BOOLEAN, PRIMARY KEY (client_id, ci_id))"
    )
    for decision in decisions:
        db.execute("INSERT INTO link_decisions VALUES (?, ?, ?)", decision)
    db.execute(LINKS, {"max_shared": MAX_SHARED, "sure": SURE})
    return rows(db.execute("SELECT * FROM links ORDER BY client_id, rank DESC, ci_id"))


def reconcile(db: duckdb.DuckDBPyConnection) -> list[Row]:
    """What differs, after ``link``: kinds, ids and the name of the attribute.

    Never a value: an owner is personal data (ADR 140). Which side is right is not said.
    """
    return rows(db.execute(FINDINGS))
