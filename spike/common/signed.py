"""The reports that the maintainer approved: a signed list of fingerprints (ADR 137, 139).

One line for each report, ``<sha256 of its SQL>  <name of the report>``, and a detached
minisign signature of the file with the trusted comment ``xomtra-reports-v1 <number>``.
The list and the public key belong to the installation, not to the place where the reports
are kept: who can change a report there cannot approve it.
"""

import hashlib
import re

from hacore.news.minisign import SignatureError, public_key, verify

# A name in printable ASCII and without a space at its ends: whoever signs sees what they sign.
LINE = re.compile(r"([0-9a-f]{64})  ([!-~](?:[ -~]{0,198}[!-~])?)")
# The purpose, so that no other file signed by the key passes, and the number of the list.
COMMENT = re.compile(r"xomtra-reports-v1 ([1-9][0-9]{0,8})", re.ASCII)
LIST_LIMIT = 1_000_000  # bytes


class ApprovalError(Exception):
    """The list is not one that the maintainer signed."""


def fingerprint(sql: str) -> str:
    """Of the exact text; only the kind of the line ends does not count."""
    return hashlib.sha256(sql.replace("\r\n", "\n").encode(errors="surrogatepass")).hexdigest()


class Approved:
    """The approved reports: name -> fingerprint of the SQL. A signed list is the only way to
    make one, so a connector that asks for it cannot be given a list nobody signed.

    ``oldest`` is the lowest number of a list that is still accepted. It is kept with the
    public key: raise it when a report is no longer approved, or its old list stays good.
    """

    def __init__(self, content: bytes, signature: bytes, key: str, oldest: int) -> None:
        if len(content) > LIST_LIMIT:
            raise ApprovalError("the list of reports is too large")
        try:
            pinned = public_key("reports", key)
            signed = verify(content, signature, {pinned.key_id: pinned})
            lines = content.decode().split("\n")
        except (SignatureError, UnicodeDecodeError) as err:
            raise ApprovalError(f"the list of reports is refused: {err}") from None
        comment = COMMENT.fullmatch(signed.trusted_comment)
        if not comment:
            raise ApprovalError("the signature is for something else than a list of reports")
        if int(comment[1]) < oldest:
            raise ApprovalError("the list of reports is an old one")
        found: dict[str, str] = {}
        for number, line in enumerate(lines, 1):
            if not line and number == len(lines):
                continue
            match = LINE.fullmatch(line)
            if not match or match[2] in found:
                raise ApprovalError(f"line {number} of the list of reports is wrong")
            found[match[2]] = match[1]
        self._reports = found

    def __contains__(self, report: str) -> bool:
        return report in self._reports

    def allows(self, report: str, sql: object) -> bool:
        return isinstance(sql, str) and self._reports.get(report) == fingerprint(sql)
