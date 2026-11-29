"""News channel of xomtra (ADR 075): signed news from news.xomtra.com, shown in the admin.

Only the admin GUI will use this package. Nothing from it goes to a model, the MCP
server or the ingest (ADR 075 §6). This part verifies a downloaded file:
:func:`hacore.news.feed.accept` checks the minisign signature before anything is parsed,
then the strict JSON, its limits, the sequence number per key, the expiry and revocation.
Download, schedule and state in the database follow in a separate change.
"""
