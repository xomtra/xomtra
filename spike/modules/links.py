"""M17 and D10: which client is which CI of the CMDB, and what differs between the two.

Works on ``clients`` of the backup server and ``items`` of the CMDB, named as in
``spike/synth``. A wrong link makes false findings, so a pair is linked without a person
only when its proof is strong and nothing else fits as well (ADR 139):

====  ==========================================================  =========
rank  proof                                                       state
====  ==========================================================  =========
9     a person said so                                            linked
5     the same full name (FQDN) and address                       linked
4     the same full name                                          linked
3     the same short name and address, full names do not disagree  linked
2     the same short name, or name and address, full names differ   proposed
1     only the same address                                       proposed
====  ==========================================================  =========

The same short name in another domain and with another address is another server. A value
that more than ``MAX_SHARED`` rows have proves nothing, nor does ``localhost`` or an address
that every machine can have. A retired CI is never linked without a person: the name can
belong to its successor by now, so an active one that fits as well goes first.

What looks like a server that is already linked elsewhere (a second CI or client of the same
name) waits for a person too, unless only the address says so: that one is explained.

What waits for a person is not a finding: "missing in the CMDB" and "cannot be linked" are
different things.
"""

from collections.abc import Iterable

import duckdb

from spike.modules.episodes import Row, rows

MAX_SHARED = 5
SURE = 3

# All but ``clean`` take a text that is clean. A name with a dot is a full name, but not when it
# is an address. An address of a host can come with the mask of its network (192.0.2.5/24); the
# address of a network keeps it.
MACROS = r"""
CREATE OR REPLACE TEMP MACRO clean(t) AS nullif(rtrim(trim(
    regexp_replace(lower(nfc_normalize(t)), '[\s\p{Z}]+', ' ', 'g')), '.'), '');
CREATE OR REPLACE TEMP MACRO is_address(t) AS regexp_full_match(t, '[0-9./]+|.*:.*:.*');
CREATE OR REPLACE TEMP MACRO full_name(t) AS
    CASE WHEN regexp_full_match(t, '[^ .]+[.][^ ]+') AND NOT is_address(t)
        AND NOT starts_with(t, 'localhost.') THEN t END;
CREATE OR REPLACE TEMP MACRO short_name(t) AS
    CASE WHEN NOT is_address(t) AND NOT regexp_full_match(t, 'localhost([.].*)?')
        THEN split_part(t, '.', 1) END;
CREATE OR REPLACE TEMP MACRO part(t, n) AS try_cast(split_part(t, '.', n) AS BIGINT);
CREATE OR REPLACE TEMP MACRO filled(t) AS CASE WHEN t = '' THEN '' ELSE
    array_to_string(list_transform(string_split(t, ':'), lambda g: lpad(g, 4, '0')), '') END;
CREATE OR REPLACE TEMP MACRO digits(t) AS CASE  -- all 32 of an IPv6 address
    WHEN t LIKE '%::%' THEN rpad(filled(split_part(t, '::', 1)),
        greatest(32 - length(filled(split_part(t, '::', 2))), 0)::INTEGER, '0')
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
CREATE OR REPLACE TEMP MACRO without_mask(t) AS CASE
    WHEN regexp_full_match(t, '[0-9]{1,3}([.][0-9]{1,3}){3}/[0-9]{1,2}'
            || '|[0-9a-f:]*:[0-9a-f:]*/[0-9]{1,3}')
        AND NOT is_network(split_part(t, '/', 1), try_cast(split_part(t, '/', 2) AS INTEGER))
    THEN split_part(t, '/', 1) ELSE t END;
CREATE OR REPLACE TEMP MACRO one_form(t) AS CASE  -- of an address without a mask
    WHEN regexp_full_match(t, '[0-9]{1,3}([.][0-9]{1,3}){3}')
        THEN regexp_replace(t, '(^|[.])0+([0-9])', '\1\2', 'g')
    WHEN regexp_full_match(t, '(([0-9a-f]{1,4}|:):?)+') AND length(digits(t)) = 32
        THEN digits(t)
    ELSE t END;
CREATE OR REPLACE TEMP MACRO not_mapped(t) AS  -- an IPv4 address written as an IPv6 one
    regexp_replace(t, '^(::|(0{1,4}:){5})ffff:([0-9.]+)$', '\3');
CREATE OR REPLACE TEMP MACRO own_address(t) AS  -- not one that every machine can have
    CASE WHEN NOT regexp_matches(t,
        '^(127[.]|0[.]0[.]0[.]0$|169[.]254[.]|fe[89ab]|0{31}[01]$)') THEN t END;
-- The same words with other signs and spaces between them; a dot or a space in a number stays.
CREATE OR REPLACE TEMP MACRO words(t) AS nullif(replace(regexp_replace(regexp_replace(
    regexp_replace(regexp_replace(t, '[^\p{L}\p{N}.]+', ' ', 'g'),
        '[.]([^0-9]|$)', ' \1', 'g'), '(^|[^0-9])[.]', '\1 ', 'g'),
    '([0-9]) +([0-9])', '\1_\2', 'g'), ' ', ''), '');
CREATE OR REPLACE TEMP MACRO mails(t) AS
    regexp_extract_all(t, '[^\s<>(),;:"]+@[^\s<>(),;:"]+');
CREATE OR REPLACE TEMP MACRO person(t) AS  -- the mail address, with or without a name to it
    CASE WHEN len(mails(t)) = 1 THEN mails(t)[1] ELSE t END;
"""

# Names and addresses of one side in one form. In steps, as a macro is copied for every use
# of its argument.
SIDE = """
CREATE OR REPLACE TEMP TABLE {side}_clean AS
SELECT {key}, clean({full}) AS a, clean({other}) AS b, clean(ip) AS ip,
    {retired} AS retired
FROM {source};
CREATE OR REPLACE TEMP TABLE {side}_parts AS
SELECT {key}, coalesce(full_name(a), full_name(b)) AS fqdn,
    [short_name(a), short_name(b)] AS names, without_mask(ip) AS ip, retired
FROM {side}_clean;
CREATE OR REPLACE TEMP TABLE {side} AS
SELECT * REPLACE (one_form(not_mapped(ip)) AS ip) FROM {side}_parts;
"""
SIDES = SIDE.format(
    side="client_side",
    key="client_id",
    full="host_name",
    other="display_name",
    retired="false",
    source="clients",
) + SIDE.format(
    side="ci_side",
    key="ci_id",
    full="fqdn",
    other="name",
    retired="coalesce(clean(status) = 'retired', false)",
    source="items",
)


LINKS = """
CREATE OR REPLACE TEMP TABLE links AS
WITH c AS (
    SELECT client_id, fqdn, names, own_address(ip) AS ip FROM client_side
), i AS (
    SELECT ci_id, fqdn, names, own_address(ip) AS ip, retired FROM ci_side
), client_keys AS (
    SELECT client_id, key, value FROM (
        SELECT client_id, 'fqdn' AS key, fqdn AS value FROM c
        UNION ALL SELECT client_id, 'name', unnest(list_distinct(names)) FROM c
        UNION ALL SELECT client_id, 'ip', ip FROM c
    ) WHERE value IS NOT NULL
    QUALIFY count(*) OVER (PARTITION BY key, value) <= $max_shared
), ci_keys AS (
    SELECT ci_id, key, value FROM (
        SELECT ci_id, 'fqdn' AS key, fqdn AS value FROM i
        UNION ALL SELECT ci_id, 'name', unnest(list_distinct(names)) FROM i
        UNION ALL SELECT ci_id, 'ip', ip FROM i
    ) WHERE value IS NOT NULL
    QUALIFY count(*) OVER (PARTITION BY key, value) <= $max_shared
), pairs AS (
    SELECT client_id, ci_id, list(DISTINCT key ORDER BY key) AS keys
    FROM client_keys JOIN ci_keys USING (key, value)
    WHERE (client_id, ci_id) NOT IN (SELECT (client_id, ci_id) FROM link_decisions)
    GROUP BY client_id, ci_id
), compared AS (
    SELECT client_id, ci_id, keys, retired,
        c.fqdn <> i.fqdn AS other_name, c.ip <> i.ip AS other_ip,
        coalesce(c.names[1], c.names[2]) = coalesce(i.names[1], i.names[2]) AS first_name
    FROM pairs JOIN c USING (client_id) JOIN i USING (ci_id)
), ranked AS (
    SELECT client_id, ci_id, keys, NOT retired AS may_link,
        CASE
            WHEN list_contains(keys, 'fqdn') THEN if(list_contains(keys, 'ip'), 5, 4)
            WHEN keys = ['ip', 'name'] THEN if(other_name OR NOT first_name, 2, 3)
            WHEN keys = ['name'] THEN if(other_name AND other_ip AND first_name, 0, 2)
            ELSE 1
        END AS rank
    FROM compared
    UNION ALL
    SELECT client_id, ci_id, ['person'], true, 9
    FROM link_decisions JOIN c USING (client_id) JOIN i USING (ci_id) WHERE same
), judged AS (
    SELECT client_id, ci_id, keys, rank, may_link,
        may_link AND rank >= $sure
            AND rank = max(rank) OVER (PARTITION BY client_id)
            AND rank = max(rank) OVER (PARTITION BY ci_id)
            AND count(*) FILTER (WHERE may_link) OVER (PARTITION BY client_id, rank) = 1
            AND count(*) OVER (PARTITION BY ci_id, rank) = 1 AS linked
    FROM ranked WHERE rank > 0
), open AS (
    SELECT *, client_id NOT IN (SELECT client_id FROM judged WHERE linked) AS client_open,
        ci_id NOT IN (SELECT ci_id FROM judged WHERE linked) AS ci_open
    FROM judged
)
SELECT client_id, ci_id, keys, rank, if(linked, 'linked', 'proposed') AS state
FROM open
WHERE linked OR (client_open AND ci_open)
    OR (rank > 1 AND (client_open OR (ci_open AND may_link)))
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
        if(words(clean(c.os)) <> words(clean(i.os)), 'os', NULL),
        if(person(clean(c.owner)) <> person(clean(i.owner)), 'owner', NULL),
        if(a.ip <> b.ip, 'ip', NULL)
    ]) AS attribute
    FROM links JOIN clients c USING (client_id) JOIN items i USING (ci_id)
    JOIN client_side a USING (client_id) JOIN ci_side b USING (ci_id)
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
    db.execute(SIDES)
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
