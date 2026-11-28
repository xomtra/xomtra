"""First-start setup of the compose edition (ADR 077).

Until Home Assistant is connected nobody can sign in with a Home Assistant account, so
the setup page accepts a one-time code instead (:mod:`.bootstrap`, ADR 098 N4: random,
stored as a hash, valid 24 hours, used up when the connection is stored). The whole
link is written to the log of the admin container (``docker compose logs admin``) at the
start and printed on demand by ``docker compose exec admin xomtra-admin setup-link``,
which the installation runs right after ``docker compose up -d``; each call issues a new
code. From the stored connection on, the page is for signed-in administrators only (to
change the URL or the token).

With Entra ID the same command issues the code that makes the first admin of xomtra
(ADR 097 B3): whoever signs in through that link becomes ``xomtra.Admin``.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

PATH = "/setup"


def setup_url(base_url: str, prefix: str, code: str) -> str:
    return f"{base_url.rstrip('/')}{prefix}{PATH}?code={code}"


def admin_url(base_url: str, prefix: str, code: str) -> str:
    """Sign-in that makes the signed-in Entra user an admin of xomtra (ADR 097 B3)."""
    return f"{base_url.rstrip('/')}{prefix}/login?bootstrap={code}"


def log_setup_link(url: str) -> None:
    bar = "=" * 78
    logger.warning(
        "\n%s\nxomtra is not connected to Home Assistant yet. Finish the setup in a browser"
        " on your network:\n\n    %s\n\nThe browser warns about the certificate of xomtra's"
        " own certificate authority; continue to the page (see docs/setup/docker.md).\n%s",
        bar,
        url,
        bar,
    )


def log_admin_link(url: str) -> None:
    bar = "=" * 78
    logger.warning(
        "\n%s\nxomtra has no admin yet. Sign in with the Entra account that should manage"
        " xomtra through this link (valid 24 hours, once):\n\n    %s\n%s",
        bar,
        url,
        bar,
    )
