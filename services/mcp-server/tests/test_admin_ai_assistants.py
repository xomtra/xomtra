"""The page AI assistants (ADR 132): the pending card, the choice internet or LAN, the
guides per mode and the guide for clients. Who may use the actions is in
test_authz_matrix_admin.py; the lists of other roles in test_negative_my_token.py."""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from xomtra_mcp.access import ADMIN, READER, MemoryAccessStore, SessionInfo, pairing_hash
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.tokens import MemoryTokenStore
from xomtra_testing.roles import give_role

BASE = "https://xomtra.lan"
POST = {"sec-fetch-site": "same-origin", "origin": BASE}
CODE = "123456"
TENANT = "00000000-0000-0000-0000-0000000000cc"
MODES = [("ha", "local"), ("ha", "public"), ("entra", "local"), ("entra", "public")]


class Setup:
    """An admin and two Readers; with HA sign-in each Reader has a pending connector."""

    def __init__(self, auth_mode: str = "ha", access_mode: str = "public") -> None:
        self.auth_mode = auth_mode
        self.access = MemoryAccessStore()
        extra: dict[str, Any] = {}
        if auth_mode == "entra":
            extra = {
                "entra_tenant_id": TENANT,
                "entra_client_id": "client",
                "entra_client_secret": SecretStr("secret"),
            }
            for who, role in (("admin", ADMIN), ("reader", READER), ("other", READER)):
                principal = f"entra:{TENANT}:o-{who}"
                self.access.entra_user_seen(principal, who, who[0], None)
                give_role(self.access, principal, role, "test")
        else:
            self.access.ha_user_seen("u-admin", "admin", True)
            for who in ("reader", "other"):
                self.access.ha_user_seen(f"u-{who}", who, False)
                self.access.set_ha_user_role(f"u-{who}", READER, "test")
                self.pending(f"s-{who}", f"u-{who}")
        settings = AdminSettings(
            auth_mode=auth_mode,  # type: ignore[arg-type]
            access_mode=access_mode,  # type: ignore[arg-type]
            base_url=BASE,  # type: ignore[arg-type]
            ha_url="http://ha.invalid:8123",
            ha_auth_url="https://ha.example.org",
            admin_session_key=SecretStr("q" * 40),
            **extra,
        )
        self.admin = AdminApp(
            settings,
            data=None,
            audit=MemoryAuditSink(),
            tokens=MemoryTokenStore(role_of=self.access.principal_role),
            access=self.access,
        )
        self.app = self.admin.build()

    def pending(self, sid: str, user: str, created: datetime | None = None) -> None:
        now = datetime.now(UTC)
        self.access.rows[sid] = SessionInfo(
            id=sid,
            idp="ha",
            subject=user,
            name=f"{user} connector",
            created_at=created or now,
            expires_at=now + timedelta(days=30),
            callback="https://claude.ai/api/mcp/auth_callback",
            pairing_hash=pairing_hash(sid, CODE),
        )

    async def client(self, who: str) -> httpx2.AsyncClient:
        entra = self.auth_mode == "entra"
        sub = f"{TENANT}:o-{who}" if entra else f"u-{who}"
        cookie = await self.admin.start_session(
            {"idp": "entra" if entra else "ha", "sub": sub, "username": who}
        )
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url=BASE,
            cookies={SESSION_COOKIE: cookie},
        )


INTERNET_STEP = "Add a custom connector in Claude, Grok or ChatGPT."
CODE_STEP = "reload this page and enter the code in the card on top."
LAN_STEP = "Issue a token below, one per device."
CARD = "<section class=pending>"


def _card(text: str) -> str:
    return text.split(CARD, 1)[1].split("</section>", 1)[0] if CARD in text else ""


async def test_the_pending_card_of_a_reader_holds_only_their_own_connector() -> None:
    s = Setup()
    async with await s.client("reader") as client:
        page = await client.get(f"{PREFIX}/tokens")
    card = _card(page.text)
    assert "s-reader" in card
    assert "s-other" not in page.text
    assert "name=role" not in card  # their own role, no choice
    assert f"action='{PREFIX}/connectors/disconnect'" in card  # Not mine: their own action
    assert "Not mine" in card
    assert "/access/disconnect" not in page.text


async def test_the_pending_card_of_an_admin_holds_every_connector_with_a_role() -> None:
    s = Setup()
    async with await s.client("admin") as client:
        page = await client.get(f"{PREFIX}/tokens")
    card = _card(page.text)
    assert "s-reader" in card
    assert "s-other" in card
    assert card.count("name=role") == 2
    assert f"action='{PREFIX}/access/disconnect'" in card
    # Connectors of others are disconnected, not "not mine" (review of #317, L1).
    assert "Not mine" not in card
    assert card.count("<button class=secondary>Disconnect</button>") == 2


async def test_the_own_pending_connector_of_an_admin_is_not_mine() -> None:
    s = Setup()
    s.pending("s-admin", "u-admin")
    async with await s.client("admin") as client:
        page = await client.get(f"{PREFIX}/tokens")
    card = _card(page.text)
    assert card.count("<button class=secondary>Not mine</button>") == 1
    assert card.count("<button class=secondary>Disconnect</button>") == 2


async def test_a_connector_pending_over_an_hour_is_not_on_the_card() -> None:
    s = Setup()
    s.pending("s-reader", "u-reader", datetime.now(UTC) - timedelta(hours=2))
    async with await s.client("reader") as client:
        page = await client.get(f"{PREFIX}/tokens")
    assert CARD not in page.text
    assert "name=code" not in page.text


async def test_a_confirmed_connector_leaves_the_card() -> None:
    s = Setup()
    async with await s.client("reader") as client:
        resp = await client.post(
            f"{PREFIX}/connectors/confirm", data={"id": "s-reader", "code": CODE}, headers=POST
        )
        assert resp.status_code == 303
        page = await client.get(f"{PREFIX}/tokens")
    assert CARD not in page.text
    assert "s-reader" in page.text  # still listed under Connected assistants


@pytest.mark.parametrize(
    ("via", "shown", "hidden"),
    [
        (None, INTERNET_STEP, LAN_STEP),
        ("internet", INTERNET_STEP, LAN_STEP),
        ("lan", LAN_STEP, INTERNET_STEP),
        ("<script>", INTERNET_STEP, LAN_STEP),
    ],
)
async def test_the_choice_selects_one_guide(via: str | None, shown: str, hidden: str) -> None:
    s = Setup()
    query = "" if via is None else f"?via={via}"
    async with await s.client("reader") as client:
        page = await client.get(f"{PREFIX}/tokens{query}")
    assert page.status_code == 200
    assert shown in page.text
    assert hidden not in page.text
    assert "<script>" not in page.text.split("<main>", 1)[1]
    assert ("id=issue" in page.text) == (via == "lan")
    assert ("id=url" in page.text) == (via != "lan")
    # The lists show under either choice.
    assert "<h2>Personal tokens</h2>" in page.text


@pytest.mark.parametrize(("auth_mode", "access_mode"), MODES)
async def test_the_guides_per_mode(auth_mode: str, access_mode: str) -> None:
    """Public HA: the choice and the code step; public Entra: the connector steps without
    a code; local: only the token guide."""
    s = Setup(auth_mode, access_mode)
    async with await s.client("reader") as client:
        page = (await client.get(f"{PREFIX}/tokens")).text
    public = access_mode == "public"
    assert ("?via=lan" in page) == (public and auth_mode == "ha")
    assert (INTERNET_STEP in page) == public
    assert (CODE_STEP in page) == (public and auth_mode == "ha")
    assert (LAN_STEP in page) == (not public)
    # The picture follows: no pairing code and no Home Assistant sign-in with Entra ID.
    entra_public = public and auth_mode == "entra"
    assert ("3 pairing code" in page) == (public and auth_mode == "ha")
    assert ("Entra ID signs you in" in page) == entra_public
    assert ("Sign in with your Home Assistant account." in page) == (public and not entra_public)


@pytest.mark.parametrize(("auth_mode", "access_mode"), MODES)
@pytest.mark.parametrize("who", ["reader", "admin"])
async def test_the_guide_for_clients_only_where_tokens_work(
    auth_mode: str, access_mode: str, who: str
) -> None:
    """/connect opens where /mcp takes personal tokens (ADR 126 O16): the local mode and
    the public mode with HA sign-in; with Entra in the public mode only the note."""
    s = Setup(auth_mode, access_mode)
    async with await s.client(who) as client:
        page = await client.get(f"{PREFIX}/connect")
    assert page.status_code == 200
    tokens = access_mode == "local" or auth_mode == "ha"
    assert ("claude mcp add" in page.text) == tokens
    assert ("only in the local access mode" in page.text) == (not tokens)
    # The own certificate exists only in the local mode (review of #317, L4).
    assert ("xomtra-ca.crt" in page.text) == (access_mode == "local")


@pytest.mark.parametrize("access_mode", ["local", "public"])
async def test_the_add_on_keeps_the_guide_for_clients_in_its_own_mode(access_mode: str) -> None:
    """Ingress (the add-on) has no connectors: /connect follows the local mode only, also
    with access_mode public (the one mode that _tokens_only adds is HA sign-in)."""
    settings = AdminSettings(
        auth_mode="ingress",
        access_mode=access_mode,  # type: ignore[arg-type]
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        admin_session_key=SecretStr("q" * 40),
    )
    admin = AdminApp(
        settings, data=None, audit=MemoryAuditSink(), tokens=MemoryTokenStore(), access=None
    )
    user = {"principal": "ha:u-admin", "roles": [ADMIN], "username": "admin"}
    assert not admin._connectors_shown()
    page = await admin.connect_page(None, user)  # type: ignore[arg-type]
    text = bytes(page.body).decode()
    assert ("claude mcp add" in text) == (access_mode == "local")
    assert ("only in the local access mode" in text) == (access_mode == "public")
    # Nor does /tokens show connector steps in the add-on (review of #317).
    tokens = await admin._public_tokens(user)
    if access_mode == "public":
        # Not the token page (no HA sign-in), so the note; but no connector steps.
        assert tokens is not None
        shown = bytes(tokens.body).decode()
        assert "only in the local access mode" in shown
        assert INTERNET_STEP not in shown
    else:
        assert tokens is None  # the token page itself, which has no connector steps
