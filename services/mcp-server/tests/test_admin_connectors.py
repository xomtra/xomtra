"""Confirming and disconnecting connectors on the page MCP tokens (ADR 126 E, RM-043
PR 3b-2). Who may use the actions is in test_authz_matrix_admin.py; the answers of the
confirmation itself are in test_access.py and test_session_confirm_db.py."""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from starlette.requests import Request

from xomtra_mcp.access import (
    ADMIN,
    READER,
    AccessStoreError,
    MemoryAccessStore,
    SessionInfo,
    pairing_hash,
)
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.audit import AuditError, MemoryAuditSink

BASE = "https://xomtra.lan"
POST = {"sec-fetch-site": "same-origin", "origin": BASE}
CODE = "123456"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"


class Setup:
    """An admin, a Reader with a pending connector and another Reader with one too."""

    def __init__(self, access_mode: str = "public", auth_mode: str = "ha") -> None:
        self.access = MemoryAccessStore()
        self.audit = MemoryAuditSink()
        self.access.ha_user_seen("u-admin", "Admina", True)
        for user in ("u-reader", "u-other"):
            self.access.ha_user_seen(user, user, False)
            self.access.set_ha_user_role(user, READER, "test")
        self.pending("s-reader", "u-reader")
        self.pending("s-other", "u-other")
        settings = AdminSettings(
            auth_mode=auth_mode,  # type: ignore[arg-type]
            access_mode=access_mode,  # type: ignore[arg-type]
            base_url=BASE,  # type: ignore[arg-type]
            ha_url="http://ha.invalid:8123",
            ha_auth_url="https://ha.example.org",
            admin_session_key=SecretStr("c" * 40),
        )
        self.admin = AdminApp(settings, data=None, audit=self.audit, access=self.access)
        self.app = self.admin.build()

    def pending(self, sid: str, user: str, created: datetime | None = None) -> SessionInfo:
        now = datetime.now(UTC)
        row = SessionInfo(
            id=sid,
            idp="ha",
            subject=user,
            name=f"{user} connector",
            created_at=created or now,
            expires_at=now + timedelta(days=30),
            callback=CALLBACK,
            pairing_hash=pairing_hash(sid, CODE),
        )
        self.access.rows[sid] = row
        return row

    async def client(self, sub: str) -> httpx2.AsyncClient:
        cookie = await self.admin.start_session({"idp": "ha", "sub": sub, "username": sub})
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url=BASE,
            cookies={SESSION_COOKIE: cookie},
        )

    def records(self, tool: str) -> list[Any]:
        return [r for r in self.audit.records if r.tool == f"admin:{tool}"]


async def test_the_owner_sees_and_confirms_only_their_own_connector() -> None:
    s = Setup()
    async with await s.client("u-reader") as client:
        page = await client.get(f"{PREFIX}/tokens")
        assert "s-reader" in page.text
        assert "claude.ai" in page.text
        assert f"{PREFIX}/connectors/confirm" in page.text
        assert "s-other" not in page.text
        assert "Never enter a code that someone else sent you" in page.text
        assert "/access/disconnect" not in page.text
        # The role in the form and a principal field are ignored (L2 of #274).
        done = await client.post(
            f"{PREFIX}/connectors/confirm",
            data={"id": "s-reader", "code": " 123 456 ", "role": ADMIN, "by": "ha:u-admin"},
            headers=POST,
        )
        assert done.status_code == 303
        theirs = await client.post(
            f"{PREFIX}/connectors/confirm",
            data={"id": "s-other", "code": CODE, "by": "ha:u-other"},
            headers=POST,
        )
        assert theirs.status_code == 400
        assert "Only the owner of a connector or an admin" in theirs.text
    mine, other = s.access.rows["s-reader"], s.access.rows["s-other"]
    assert (mine.state, mine.role, mine.confirmed_by) == ("confirmed", READER, "ha:u-reader")
    assert (other.state, other.pairing_failures) == ("pending", 0)
    results = [r.arguments["result"] for r in s.records("connector_confirm")]
    assert results == ["ok", "not_allowed"]
    assert len(s.records("connector_confirm_attempt")) == 2
    assert all(CODE not in str(r.arguments) for r in s.audit.records)


async def test_the_admin_confirms_any_connector_with_the_reader_role() -> None:
    s = Setup()
    async with await s.client("u-admin") as client:
        page = await client.get(f"{PREFIX}/tokens")
        assert "s-reader" in page.text
        assert "s-other" in page.text
        assert f"<option value={READER} selected>" in page.text
        refused = await client.post(
            f"{PREFIX}/connectors/confirm",
            data={"id": "s-other", "code": CODE, "role": ADMIN},
            headers=POST,
        )
        assert refused.status_code == 400  # a Reader's connector never gets Admin
        done = await client.post(
            f"{PREFIX}/connectors/confirm",
            data={"id": "s-other", "code": CODE, "role": READER},
            headers=POST,
        )
        assert done.status_code == 303
    row = s.access.rows["s-other"]
    assert (row.state, row.role, row.confirmed_by) == ("confirmed", READER, "ha:u-admin")


@pytest.mark.parametrize("code", ["", "12345", "1234567", "abcdef", "12345x"])
async def test_a_malformed_code_is_refused_before_the_database(code: str) -> None:
    s = Setup()
    async with await s.client("u-reader") as client:
        resp = await client.post(
            f"{PREFIX}/connectors/confirm", data={"id": "s-reader", "code": code}, headers=POST
        )
    assert resp.status_code == 400
    assert "six digits" in resp.text
    assert s.access.rows["s-reader"].pairing_failures == 0
    assert not s.records("connector_confirm_attempt")
    (record,) = s.records("connector_confirm")
    assert (record.decision, record.error) == ("denied", "code")


async def test_wrong_codes_are_audited_and_the_fifth_disconnects() -> None:
    s = Setup()
    async with await s.client("u-reader") as client:
        for _ in range(5):
            resp = await client.post(
                f"{PREFIX}/connectors/confirm",
                data={"id": "s-reader", "code": "654321"},
                headers=POST,
            )
            assert resp.status_code == 400
        assert "disconnected" in resp.text
    assert s.access.rows["s-reader"].revoked_at is not None
    results = [r.arguments["result"] for r in s.records("connector_confirm")]
    assert results == ["wrong_code"] * 4 + ["revoked"]


async def test_an_expired_connector_has_no_confirm_form() -> None:
    s = Setup()
    s.pending("s-reader", "u-reader", datetime.now(UTC) - timedelta(hours=2))
    async with await s.client("u-reader") as client:
        page = await client.get(f"{PREFIX}/tokens")
        assert "s-reader" in page.text
        assert "/connectors/confirm" not in page.text
        resp = await client.post(
            f"{PREFIX}/connectors/confirm", data={"id": "s-reader", "code": CODE}, headers=POST
        )
    assert resp.status_code == 400
    assert "more than an hour" in resp.text


async def test_without_audit_nothing_is_confirmed() -> None:
    s = Setup()

    async def broken(record: Any) -> None:
        raise AuditError("down")

    async with await s.client("u-reader") as client:
        s.audit.write = broken  # type: ignore[method-assign]
        resp = await client.post(
            f"{PREFIX}/connectors/confirm", data={"id": "s-reader", "code": CODE}, headers=POST
        )
    assert resp.status_code == 503
    assert s.access.rows["s-reader"].state == "pending"


async def test_the_owner_disconnects_only_their_own_connector() -> None:
    s = Setup()
    async with await s.client("u-reader") as client:
        for sid in ("s-other", "s-reader"):
            resp = await client.post(
                f"{PREFIX}/connectors/disconnect", data={"id": sid}, headers=POST
            )
            assert resp.status_code == 303
    assert s.access.rows["s-other"].revoked_at is None
    assert s.access.rows["s-reader"].revoked_by == "ha:u-reader"
    outcomes = [r.outcome for r in s.records("connector_disconnect")]
    assert outcomes == ["error", "ok"]


@pytest.mark.parametrize("path", ["/connectors/confirm", "/connectors/disconnect"])
async def test_nothing_happens_in_the_local_mode(path: str) -> None:
    s = Setup("local")
    async with await s.client("u-reader") as client:
        page = await client.get(f"{PREFIX}/tokens")
        assert "s-reader" not in page.text
        resp = await client.post(
            f"{PREFIX}{path}", data={"id": "s-reader", "code": CODE}, headers=POST
        )
    assert resp.status_code == 303
    row = s.access.rows["s-reader"]
    assert (row.state, row.revoked_at) == ("pending", None)


@pytest.mark.parametrize("role", ["", "xomtra.Owner", "xomtra.admin", None])
async def test_an_admin_without_a_known_role_confirms_nothing(role: str | None) -> None:
    s = Setup()
    data = {"id": "s-other", "code": CODE} | ({} if role is None else {"role": role})
    async with await s.client("u-admin") as client:
        resp = await client.post(f"{PREFIX}/connectors/confirm", data=data, headers=POST)
    assert resp.status_code == 400
    row = s.access.rows["s-other"]
    assert (row.state, row.pairing_failures) == ("pending", 0)
    assert not s.records("connector_confirm_attempt")
    (record,) = s.records("connector_confirm")
    assert record.error == "unknown_role"


async def test_a_confirmation_without_its_record_is_undone() -> None:
    s = Setup()
    write = s.audit.write

    async def answer_fails(record: Any) -> None:
        if record.tool == "admin:connector_confirm":
            raise AuditError("down")
        await write(record)

    async with await s.client("u-reader") as client:
        s.audit.write = answer_fails  # type: ignore[method-assign]
        resp = await client.post(
            f"{PREFIX}/connectors/confirm", data={"id": "s-reader", "code": CODE}, headers=POST
        )
    assert resp.status_code == 503
    row = s.access.rows["s-reader"]
    assert row.revoked_by == "audit unavailable"
    assert not row.active()
    assert len(s.records("connector_confirm_attempt")) == 1


@pytest.mark.parametrize(
    ("auth_mode", "access_mode"), [("entra", "public"), ("ingress", "public"), ("none", "public")]
)
@pytest.mark.parametrize("action", ["connector_confirm", "connector_disconnect"])
async def test_nothing_happens_without_ha_sign_in(
    auth_mode: str, access_mode: str, action: str
) -> None:
    """The gate itself, past the role check: only the public mode with HA sign-in."""
    access = MemoryAccessStore()
    access.ha_user_seen("u-reader", "u-reader", False)
    access.set_ha_user_role("u-reader", READER, "test")
    holder = Setup.__new__(Setup)
    holder.access = access
    holder.pending("s-reader", "u-reader")
    entra: dict[str, Any] = (
        {
            "entra_tenant_id": "00000000-0000-0000-0000-0000000000aa",
            "entra_client_id": "client",
            "entra_client_secret": SecretStr("secret"),
        }
        if auth_mode == "entra"
        else {}
    )
    settings = AdminSettings(
        auth_mode=auth_mode,  # type: ignore[arg-type]
        access_mode=access_mode,  # type: ignore[arg-type]
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("c" * 40),
        **entra,
    )
    audit = MemoryAuditSink()
    admin = AdminApp(settings, data=None, audit=audit, access=access)
    body = b"id=s-reader&code=123456"

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request({"type": "http", "method": "POST", "headers": [], "path": "/"}, receive)
    user = {"principal": "ha:u-reader", "roles": [READER], "username": "u-reader"}
    resp = await getattr(admin, action)(request, user)
    assert resp.status_code == 303
    assert (access.rows["s-reader"].state, access.rows["s-reader"].revoked_at) == ("pending", None)
    assert not audit.records


async def test_a_failed_undo_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    s = Setup()
    write = s.audit.write

    async def answer_fails(record: Any) -> None:
        if record.tool == "admin:connector_confirm":
            raise AuditError("down")
        await write(record)

    def store_fails(*_: Any) -> bool:
        raise AccessStoreError("down")

    async with await s.client("u-reader") as client:
        s.audit.write = answer_fails  # type: ignore[method-assign]
        s.access.revoke_session = store_fails  # type: ignore[method-assign]
        resp = await client.post(
            f"{PREFIX}/connectors/confirm", data={"id": "s-reader", "code": CODE}, headers=POST
        )
    assert resp.status_code == 503
    assert "s-reader confirmed without its audit record" in caplog.text


async def test_a_user_without_a_principal_sees_and_changes_nothing() -> None:
    s = Setup()
    user = {"principal": None, "roles": [READER], "username": "ghost"}
    assert await s.admin._connectors(user) == ""
    body = b"id=s-reader&code=123456"

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    for action in ("connector_confirm", "connector_disconnect"):
        request = Request({"type": "http", "method": "POST", "headers": [], "path": "/"}, receive)
        await getattr(s.admin, action)(request, user)
    row = s.access.rows["s-reader"]
    assert (row.state, row.revoked_at, row.pairing_failures) == ("pending", None, 0)
    (confirm,) = s.records("connector_confirm")
    assert confirm.arguments["result"] == "not_allowed"
    (gone,) = s.records("connector_disconnect")
    assert gone.outcome == "error"


async def test_without_audit_nothing_is_disconnected() -> None:
    s = Setup()

    async def broken(record: Any) -> None:
        raise AuditError("down")

    async with await s.client("u-reader") as client:
        s.audit.write = broken  # type: ignore[method-assign]
        resp = await client.post(
            f"{PREFIX}/connectors/disconnect", data={"id": "s-reader"}, headers=POST
        )
    assert resp.status_code == 503
    assert s.access.rows["s-reader"].revoked_at is None


async def test_a_store_error_still_answers_the_attempt() -> None:
    s = Setup()

    def store_fails(*_: Any) -> str:
        raise AccessStoreError("down")

    async with await s.client("u-reader") as client:
        s.access.confirm_session = store_fails  # type: ignore[method-assign]
        resp = await client.post(
            f"{PREFIX}/connectors/confirm", data={"id": "s-reader", "code": CODE}, headers=POST
        )
    assert resp.status_code == 503
    (answer,) = s.records("connector_confirm")
    assert answer.arguments["result"] == "store"


async def test_an_old_own_connector_is_found_behind_500_newer_ones() -> None:
    """N-047: the own connectors are looked up by owner, not filtered from the 500
    newest connectors of everyone."""
    s = Setup()
    old = datetime.now(UTC) - timedelta(days=3)
    s.pending("s-reader", "u-reader", old)
    for i in range(501):
        s.pending(f"s-other-{i}", "u-other")
    assert "s-reader" not in {x.id for x in s.access.sessions()[:500]}
    async with await s.client("u-reader") as client:
        page = await client.get(f"{PREFIX}/tokens")
        assert "s-reader" in page.text
        assert "s-other-0" not in page.text
        resp = await client.post(
            f"{PREFIX}/connectors/disconnect", data={"id": "s-reader"}, headers=POST
        )
    assert resp.status_code == 303
    assert s.access.rows["s-reader"].revoked_by == "ha:u-reader"
