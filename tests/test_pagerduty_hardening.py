"""
Task 23: PagerDuty Webhook Hardening Tests
==========================================
Tests every rule of Task 23 as nexops_app_role:
- Invalid/forged uid -> 401 (no uid.split('.') fallback)
- DB error during user lookup -> 503
- Any matching v1= segment in X-PagerDuty-Signature accepted
- Dispatch path: healthy (enqueued + heartbeat present) skips in-process;
  enqueue failed -> runs in-process; heartbeat missing -> runs in-process
- connect_pagerduty local mode stores random per-user secret (token_hex(32))
- PAGERDUTY_WEBHOOK_SECRET setting removed
- Both status endpoints report reconnect_required when access token exists but webhook secret is missing
"""

import hashlib
import hmac
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.integrations import (
    _make_pd_uid_token,
    get_integration_status,
    get_pagerduty_status,
)
from app.api.routes.webhooks import verify_pagerduty_signature
from app.core.config import settings
from app.core.crypto import decrypt_secret, encrypt_secret
from app.core.database import get_session
from app.core.rls import set_tenant_context
from app.core.security import get_current_user
from app.main import app
from app.models.repo import Repo
from app.models.user import User
from app.models.workspace import Workspace
from tests.conftest import owner_session


def _sign(body: bytes, secret: str) -> str:
    return "v1=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _mock_request(body: bytes, headers: dict[str, str], query: str) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "query_string": query.encode(),
    }
    req = Request(scope)

    async def receive():
        return {"type": "http.request", "body": body}

    req._receive = receive
    return req


@pytest.mark.asyncio
async def test_invalid_uid_token_returns_401():
    """Invalid/forged uid (even with <real_uid>.bad_sig) must return 401."""
    uid = uuid.uuid4().hex[:8]
    user_id = f"usr-pd401-{uid}"
    ws_id = f"ws-pd401-{uid}"
    secret = "user-secret-pd401-12345"

    async with owner_session() as s:
        s.add(Workspace(id=ws_id, name="PD 401", color="blue"))
        await s.flush()
        s.add(
            User(
                id=user_id,
                email=f"pd401-{uid}@test.local",
                full_name="PD 401 User",
                workspace_id=ws_id,
                pagerduty_webhook_secret=encrypt_secret(secret),
            )
        )
        await s.commit()

    body = json.dumps({"event": {"id": "e1", "event_type": "incident.triggered"}}).encode()
    sig = _sign(body, secret)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await client.post(
                f"/api/v1/webhooks/pagerduty?uid={user_id}.forged_sig",
                content=body,
                headers={"X-PagerDuty-Signature": sig, "Content-Type": "application/json"},
            )
        assert res.status_code == 401, f"Expected 401 for forged uid, got {res.status_code}: {res.text}"
    finally:
        async with owner_session() as s:
            u = await s.get(User, user_id)
            if u:
                await s.delete(u)
            w = await s.get(Workspace, ws_id)
            if w:
                await s.delete(w)
            await s.commit()


@pytest.mark.asyncio
async def test_db_error_during_lookup_returns_503():
    """Database failure during user lookup in verify_pagerduty_signature must return 503."""
    user_id = f"usr-pddb-{uuid.uuid4().hex[:8]}"
    signed_uid = _make_pd_uid_token(user_id)
    body = json.dumps({"event": {"id": "e2", "event_type": "incident.triggered"}}).encode()
    req = _mock_request(body, {"X-PagerDuty-Signature": _sign(body, "any")}, f"uid={signed_uid}")

    mock_session = AsyncMock()
    mock_session.execute.side_effect = RuntimeError("DB connection down")

    with pytest.raises(HTTPException) as exc_info:
        await verify_pagerduty_signature(req, session=mock_session)
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Service temporarily unavailable."


@pytest.mark.asyncio
async def test_multi_v1_signature_accepts_any_matching_value():
    """X-PagerDuty-Signature with multiple v1= values must accept if any matches."""
    plain_secret = "multi-v1-secret-12345"
    user_id = f"usr-mv1-{uuid.uuid4().hex[:8]}"
    test_user = User(
        id=user_id,
        email="mv1@nexops.local",
        workspace_id=f"ws-mv1-{uuid.uuid4().hex[:8]}",
        pagerduty_webhook_secret=encrypt_secret(plain_secret),
    )
    signed_uid = _make_pd_uid_token(user_id)
    body = json.dumps({"event": {"id": "e3", "event_type": "incident.triggered"}}).encode()
    valid_sig = _sign(body, plain_secret)
    header_val = f"v1=0000000000000000, {valid_sig}"

    req = _mock_request(body, {"X-PagerDuty-Signature": header_val}, f"uid={signed_uid}")
    mock_session = AsyncMock()
    mock_scalars = MagicMock()
    mock_scalars.first.return_value = test_user
    mock_result = MagicMock()
    mock_result.scalars.return_value = mock_scalars
    mock_session.execute.return_value = mock_result

    await verify_pagerduty_signature(req, session=mock_session)
    assert getattr(req.state, "verified_pd_user", None) is test_user


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enqueue_ok,heartbeat_val,expect_in_process",
    [
        (True, "2026-12-29T00:00:00", False),  # healthy: enqueued + heartbeat present
        (False, "2026-12-29T00:00:00", True),  # enqueue failed -> in-process
        (True, None, True),                    # heartbeat missing -> in-process
    ],
)
async def test_dispatch_single_path_cases(enqueue_ok, heartbeat_val, expect_in_process):
    """
    PagerDuty webhook runs in-process ONLY if enqueue_event fails OR
    nexops:worker:heartbeat is missing/unreadable.
    """
    uid = uuid.uuid4().hex[:8]
    ws_id = f"ws-disp-{uid}"
    user_id = f"usr-disp-{uid}"
    repo_id = f"repo-disp-{uid}"
    secret = f"secret-disp-{uid}"

    async with owner_session() as s:
        s.add(Workspace(id=ws_id, name="Disp WS", color="blue"))
        await s.flush()
        s.add(
            User(
                id=user_id,
                email=f"disp-{uid}@test.local",
                full_name="Disp User",
                workspace_id=ws_id,
                pagerduty_webhook_secret=encrypt_secret(secret),
            )
        )
        await s.flush()
        s.add(Repo(id=repo_id, workspace_id=ws_id, name=f"svc-{uid}", owner="org"))
        await s.commit()

    signed_uid = _make_pd_uid_token(user_id)
    payload = {
        "event": {
            "id": f"pd-evt-{uid}",
            "event_type": "incident.triggered",
            "data": {
                "id": f"pd-inc-{uid}",
                "title": "Test outage",
                "service": {"summary": f"svc-{uid}"},
            },
        }
    }
    body = json.dumps(payload).encode()
    sig = _sign(body, secret)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = heartbeat_val

    try:
        with (
            patch("app.services.queue_service.enqueue_event", new=AsyncMock(return_value=enqueue_ok)),
            patch("app.core.redis.redis_client", mock_redis),
            patch("app.api.routes.events._run_automation", new=AsyncMock()) as mock_bg,
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                res = await client.post(
                    f"/api/v1/webhooks/pagerduty?uid={signed_uid}",
                    content=body,
                    headers={"X-PagerDuty-Signature": sig, "Content-Type": "application/json"},
                )
        assert res.status_code == 200, res.text
        if expect_in_process:
            assert mock_bg.await_count == 1, "Expected in-process _run_automation fallback to run"
        else:
            assert mock_bg.await_count == 0, "Expected NO in-process _run_automation when worker is healthy"
    finally:
        async with owner_session() as s:
            from sqlalchemy import text
            await s.execute(text("DELETE FROM events WHERE workspace_id = :ws"), {"ws": ws_id})
            r = await s.get(Repo, repo_id)
            if r:
                await s.delete(r)
            u = await s.get(User, user_id)
            if u:
                await s.delete(u)
            w = await s.get(Workspace, ws_id)
            if w:
                await s.delete(w)
            await s.commit()


@pytest.mark.asyncio
async def test_connect_pagerduty_local_uses_random_per_user_secret():
    """connect_pagerduty in local mode must generate a random per-user 64-hex secret."""
    uid = uuid.uuid4().hex[:8]
    ws_id = f"ws-pdconn-{uid}"
    u1_id, u2_id = f"usr-pdconn1-{uid}", f"usr-pdconn2-{uid}"

    async with owner_session() as s:
        s.add(Workspace(id=ws_id, name="PD Conn", color="blue"))
        await s.flush()
        s.add(User(id=u1_id, email=f"pd1-{uid}@test.local", full_name="PD1 User", workspace_id=ws_id, email_verified=True))
        s.add(User(id=u2_id, email=f"pd2-{uid}@test.local", full_name="PD2 User", workspace_id=ws_id, email_verified=True))
        await s.commit()

    current_u = {"u": User(id=u1_id, email=f"pd1-{uid}@test.local", workspace_id=ws_id, email_verified=True)}

    async def _override_user(session: AsyncSession = Depends(get_session)):
        await set_tenant_context(session, workspace_id=ws_id, user_id=current_u["u"].id)
        return current_u["u"]

    app.dependency_overrides[get_current_user] = _override_user

    try:
        with (
            patch("app.services.pagerduty_service.pagerduty_service.validate_token", new=AsyncMock(return_value=True)),
            patch("app.api.routes.integrations._is_terms_acknowledged", new=AsyncMock(return_value=True)),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                r1 = await client.post("/api/v1/integrations/pagerduty/connect", json={"token": "tok1"})
                assert r1.status_code == 200, r1.text
                current_u["u"] = User(id=u2_id, email=f"pd2-{uid}@test.local", workspace_id=ws_id, email_verified=True)
                r2 = await client.post("/api/v1/integrations/pagerduty/connect", json={"token": "tok2"})
                assert r2.status_code == 200, r2.text

        async with owner_session() as s:
            db_u1 = await s.get(User, u1_id)
            db_u2 = await s.get(User, u2_id)
            s1 = decrypt_secret(db_u1.pagerduty_webhook_secret)
            s2 = decrypt_secret(db_u2.pagerduty_webhook_secret)
            assert len(s1) == 64 and len(s2) == 64
            assert s1 != "local-dev-dummy-secret"
            assert s1 != s2
    finally:
        app.dependency_overrides.clear()
        async with owner_session() as s:
            for u_id in (u1_id, u2_id):
                u = await s.get(User, u_id)
                if u:
                    await s.delete(u)
            w = await s.get(Workspace, ws_id)
            if w:
                await s.delete(w)
            await s.commit()


def test_pagerduty_webhook_secret_setting_removed():
    """settings must no longer define PAGERDUTY_WEBHOOK_SECRET."""
    assert not hasattr(settings, "PAGERDUTY_WEBHOOK_SECRET")


@pytest.mark.asyncio
async def test_status_endpoints_report_reconnect_required_when_secret_missing():
    """
    Both /integrations/status and /integrations/pagerduty/status must report
    reconnect_required when pagerduty_access_token exists but pagerduty_webhook_secret is None.
    """
    user_id = f"usr-miss-{uuid.uuid4().hex[:8]}"
    ws_id = f"ws-miss-{uuid.uuid4().hex[:8]}"
    test_user = User(
        id=user_id,
        email="missing-secret@nexops.local",
        workspace_id=ws_id,
        pagerduty_access_token=encrypt_secret("valid-pd-token"),
        pagerduty_webhook_secret=None,
        email_verified=True,
    )

    mock_session = AsyncMock()
    mock_session.get.return_value = test_user
    ws_result = MagicMock()
    ws_result.scalars.return_value.first.return_value = Workspace(id=ws_id, name="WS", terms_acknowledged_at=None)
    ack_result = MagicMock()
    ack_result.scalars.return_value.first.return_value = None
    mock_session.execute.side_effect = [ws_result, ack_result]

    res1 = await get_integration_status(user=test_user, session=mock_session)
    assert res1["pagerduty"]["status"] == "reconnect_required"
    assert res1["pagerduty"]["connected"] is False

    res2 = await get_pagerduty_status(user=test_user, session=mock_session)
    assert res2["status"] == "reconnect_required"
    assert res2["connected"] is False
