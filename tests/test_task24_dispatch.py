"""
Task 24: No-Worker Dispatch & Idempotent process_event Tests
============================================================
1. Tests all three callers (GitHub webhook, PagerDuty webhook, POST /api/v1/events)
   for: healthy (heartbeat present + xadd ok), heartbeat missing (no xadd, in-process),
   and xadd fails (in-process).
2. Tests stream length cap (maxlen=10000, approximate=True) on xadd.
3. Tests that process_event returns early if event.processed is already True,
   creating no second alert/reaction or incident.
"""

import hashlib
import hmac
import json
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.integrations import _make_pd_uid_token
from app.core.config import settings
from app.core.crypto import encrypt_secret
from app.core.database import async_session, get_session
from app.core.rls import set_tenant_context
from app.core.security import get_current_user
from app.main import app
from app.models.alert import Alert
from app.models.event import Event
from app.models.incident import Incident
from app.models.repo import Repo
from app.models.user import User
from app.models.workspace import Workspace
from app.services.automation_service import process_event
from tests.conftest import owner_session


def _sign_github(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _sign_pd(body: bytes, secret: str) -> str:
    return "v1=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def _seed_workspace_user_repo(prefix: str):
    uid = uuid.uuid4().hex[:8]
    ws_id = f"ws-{prefix}-{uid}"
    user_id = f"usr-{prefix}-{uid}"
    repo_id = f"repo-{prefix}-{uid}"
    repo_name = f"svc-{prefix}-{uid}"
    owner = f"org-{prefix}"
    pd_secret = f"pd-secret-{uid}"

    async with owner_session() as s:
        s.add(Workspace(id=ws_id, name=f"T24 {prefix}", color="blue"))
        await s.flush()
        s.add(
            User(
                id=user_id,
                email=f"{prefix}-{uid}@test.local",
                full_name=f"T24 {prefix} User",
                workspace_id=ws_id,
                email_verified=True,
                pagerduty_webhook_secret=encrypt_secret(pd_secret),
            )
        )
        await s.flush()
        s.add(Repo(id=repo_id, workspace_id=ws_id, user_id=user_id, name=repo_name, owner=owner))
        await s.commit()

    return uid, ws_id, user_id, repo_id, owner, repo_name, pd_secret


async def _cleanup_workspace(ws_id: str):
    async with owner_session() as s:
        for tbl in ("candidate_causes", "alerts", "incidents", "events", "deployments", "repos", "users"):
            await s.execute(text(f"DELETE FROM {tbl} WHERE workspace_id = :ws"), {"ws": ws_id})
        await s.execute(text("DELETE FROM workspaces WHERE id = :ws"), {"ws": ws_id})
        await s.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["healthy", "heartbeat_missing", "xadd_fails"])
async def test_github_webhook_dispatch(case):
    uid, ws_id, user_id, repo_id, owner, repo_name, _ = await _seed_workspace_user_repo("gh")
    payload = {
        "repository": {"full_name": f"{owner}/{repo_name}"},
        "ref": "refs/heads/main",
        "pusher": {"name": "tester"},
    }
    body = json.dumps(payload).encode()
    sig = _sign_github(body, settings.GITHUB_WEBHOOK_SECRET)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = None if case == "heartbeat_missing" else "2026-12-29T00:00:00"
    if case == "xadd_fails":
        mock_redis.xadd.side_effect = RuntimeError("redis write failed")
    else:
        mock_redis.xadd.return_value = "1-0"

    try:
        with (
            patch("app.core.redis.redis_client", mock_redis),
            patch("app.api.routes.events._run_automation", new=AsyncMock()) as mock_bg,
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                res = await client.post(
                    "/api/v1/webhooks/github",
                    content=body,
                    headers={
                        "X-GitHub-Event": "push",
                        "X-Hub-Signature-256": sig,
                        "Content-Type": "application/json",
                    },
                )
        assert res.status_code == 200, res.text
        if case == "healthy":
            assert mock_redis.xadd.await_count == 1
            kwargs = mock_redis.xadd.call_args.kwargs
            assert kwargs.get("maxlen") == 10000 and kwargs.get("approximate") is True
            assert mock_bg.await_count == 0
        elif case == "heartbeat_missing":
            assert mock_redis.xadd.await_count == 0
            assert mock_bg.await_count == 1
        else:  # xadd_fails
            assert mock_redis.xadd.await_count == 1
            assert mock_bg.await_count == 1
    finally:
        await _cleanup_workspace(ws_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["healthy", "heartbeat_missing", "xadd_fails"])
async def test_pagerduty_webhook_dispatch(case):
    uid, ws_id, user_id, repo_id, owner, repo_name, pd_secret = await _seed_workspace_user_repo("pd")
    signed_uid = _make_pd_uid_token(user_id)
    payload = {
        "event": {
            "id": f"pd-evt-{uid}",
            "event_type": "incident.triggered",
            "data": {
                "id": f"pd-inc-{uid}",
                "title": "T24 Outage",
                "service": {"summary": repo_name},
            },
        }
    }
    body = json.dumps(payload).encode()
    sig = _sign_pd(body, pd_secret)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = None if case == "heartbeat_missing" else "2026-12-29T00:00:00"
    if case == "xadd_fails":
        mock_redis.xadd.side_effect = RuntimeError("redis write failed")
    else:
        mock_redis.xadd.return_value = "1-0"

    try:
        with (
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
        if case == "healthy":
            assert mock_redis.xadd.await_count == 1
            kwargs = mock_redis.xadd.call_args.kwargs
            assert kwargs.get("maxlen") == 10000 and kwargs.get("approximate") is True
            assert mock_bg.await_count == 0
        elif case == "heartbeat_missing":
            assert mock_redis.xadd.await_count == 0
            assert mock_bg.await_count == 1
        else:  # xadd_fails
            assert mock_redis.xadd.await_count == 1
            assert mock_bg.await_count == 1
    finally:
        await _cleanup_workspace(ws_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["healthy", "heartbeat_missing", "xadd_fails"])
async def test_post_events_dispatch(case):
    uid, ws_id, user_id, repo_id, owner, repo_name, _ = await _seed_workspace_user_repo("evt")
    test_user = User(id=user_id, email=f"evt-{uid}@test.local", full_name="T24 Evt User", workspace_id=ws_id)

    async def _override_user(session: AsyncSession = Depends(get_session)):
        await set_tenant_context(session, workspace_id=ws_id, user_id=user_id)
        return test_user

    app.dependency_overrides[get_current_user] = _override_user

    mock_redis = AsyncMock()
    mock_redis.get.return_value = None if case == "heartbeat_missing" else "2026-12-29T00:00:00"
    if case == "xadd_fails":
        mock_redis.xadd.side_effect = RuntimeError("redis write failed")
    else:
        mock_redis.xadd.return_value = "1-0"

    try:
        with (
            patch("app.core.redis.redis_client", mock_redis),
            patch("app.api.routes.events._run_automation", new=AsyncMock()) as mock_bg,
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                res = await client.post(
                    "/api/v1/events",
                    json={
                        "type": "ci.failed",
                        "repo_id": repo_id,
                        "source": "github",
                        "severity": "error",
                        "message": "Build failed",
                    },
                )
        assert res.status_code == 201, res.text
        if case == "healthy":
            assert mock_redis.xadd.await_count == 1
            kwargs = mock_redis.xadd.call_args.kwargs
            assert kwargs.get("maxlen") == 10000 and kwargs.get("approximate") is True
            assert mock_bg.await_count == 0
        elif case == "heartbeat_missing":
            assert mock_redis.xadd.await_count == 0
            assert mock_bg.await_count == 1
        else:  # xadd_fails
            assert mock_redis.xadd.await_count == 1
            assert mock_bg.await_count == 1
    finally:
        app.dependency_overrides.clear()
        await _cleanup_workspace(ws_id)


@pytest.mark.asyncio
async def test_process_event_skips_already_processed_event():
    """
    Running process_event a second time on an event with processed=True must
    return early and create no second alert/reaction or incident.
    """
    uid, ws_id, user_id, repo_id, owner, repo_name, _ = await _seed_workspace_user_repo("dup")
    event_id = f"evt-dup-{uid}"

    async with owner_session() as s:
        s.add(
            Event(
                id=event_id,
                workspace_id=ws_id,
                repo_id=repo_id,
                type="ci.failed",
                source="github",
                severity="error",
                message="Duplicate CI failure",
                processed=False,
            )
        )
        await s.commit()

    try:
        async with async_session() as s:
            await set_tenant_context(s, workspace_id=ws_id, user_id=user_id)
            ev1 = await s.get(Event, event_id)
            res1 = await process_event(s, ev1)
            assert res1.get("total_actions", 0) > 0
            assert res1.get("incident_id") is not None

        async with owner_session() as s:
            alerts_after_1 = (await s.execute(text("SELECT count(*) FROM alerts WHERE workspace_id = :ws"), {"ws": ws_id})).scalar_one()
            incs_after_1 = (await s.execute(text("SELECT count(*) FROM incidents WHERE workspace_id = :ws"), {"ws": ws_id})).scalar_one()

        async with async_session() as s:
            await set_tenant_context(s, workspace_id=ws_id, user_id=user_id)
            ev2 = await s.get(Event, event_id)
            assert ev2.processed is True
            res2 = await process_event(s, ev2)
            assert res2.get("skipped") is True

        async with owner_session() as s:
            alerts_after_2 = (await s.execute(text("SELECT count(*) FROM alerts WHERE workspace_id = :ws"), {"ws": ws_id})).scalar_one()
            incs_after_2 = (await s.execute(text("SELECT count(*) FROM incidents WHERE workspace_id = :ws"), {"ws": ws_id})).scalar_one()

        assert alerts_after_2 == alerts_after_1, f"Expected no new alerts on replay, got {alerts_after_1} -> {alerts_after_2}"
        assert incs_after_2 == incs_after_1, f"Expected no new incidents on replay, got {incs_after_1} -> {incs_after_2}"
    finally:
        await _cleanup_workspace(ws_id)
