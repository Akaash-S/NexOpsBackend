"""
End-to-End In-Process Automation RLS Test (Missing Worker Heartbeat)
====================================================================
Runs as nexops_app_role (asserting current_user and rolbypassrls=false) with
Redis mocked so nexops:worker:heartbeat is missing (get returns None).
Does NOT mock dispatch_event, process_event, _run_automation, or tenant-context code.
"""

import hashlib
import hmac
import json
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import text

from app.api.routes.integrations import _make_pd_uid_token
from app.core.config import settings
from app.core.crypto import encrypt_secret
from app.core.database import async_session
from app.main import app
from tests.conftest import owner_session


def _sign_gh(body: bytes) -> str:
    return "sha256=" + hmac.new(settings.GITHUB_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()


def _sign_pd(body: bytes, secret: str) -> str:
    return "v1=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@pytest.mark.asyncio
async def test_in_process_e2e_github_push_then_pagerduty_trigger_under_rls():
    # Assert running as restricted nexops_app_role with rolbypassrls=false
    async with async_session() as s:
        role_row = (
            await s.execute(
                text("SELECT current_user, rolbypassrls FROM pg_roles WHERE rolname = current_user")
            )
        ).mappings().one()
        assert role_row["current_user"] == "nexops_app_role", f"Unexpected role: {role_row}"
        assert role_row["rolbypassrls"] is False, f"Role must have rolbypassrls=false: {role_row}"

    uid = uuid.uuid4().hex[:8]
    ws_a, ws_b = f"ws-e2e-a-{uid}", f"ws-e2e-b-{uid}"
    u_a_id, u_b_id = f"usr-e2e-a-{uid}", f"usr-e2e-b-{uid}"
    r_a_id, r_b_id = f"repo-e2e-a-{uid}", f"repo-e2e-b-{uid}"
    repo_name_a, repo_name_b = f"e2e-svc-a-{uid}", f"e2e-svc-b-{uid}"
    pd_secret_a, pd_secret_b = f"pd-e2e-a-{uid}", f"pd-e2e-b-{uid}"

    async with owner_session() as s:
        for ws, color in ((ws_a, "blue"), (ws_b, "green")):
            await s.execute(
                text(
                    "INSERT INTO workspaces (id, name, color, provider, status, show_extended_navigation, created_at, updated_at) "
                    "VALUES (:id, :name, :color, 'custom', 'connected', true, NOW(), NOW())"
                ),
                {"id": ws, "name": ws, "color": color},
            )
        for u_id, ws, em, pd_sec in (
            (u_a_id, ws_a, f"e2ea-{uid}@test.local", pd_secret_a),
            (u_b_id, ws_b, f"e2eb-{uid}@test.local", pd_secret_b),
        ):
            await s.execute(
                text(
                    "INSERT INTO users (id, email, full_name, role, workspace_id, email_verified, onboarding_completed, preferences, "
                    "pagerduty_webhook_secret, created_at, updated_at) "
                    "VALUES (:id, :em, 'E2E User', 'member', :ws, true, false, '{}', :pd_sec, NOW(), NOW())"
                ),
                {"id": u_id, "em": em, "ws": ws, "pd_sec": encrypt_secret(pd_sec)},
            )
        for rid, ws, uid_fk, name, owner in (
            (r_a_id, ws_a, u_a_id, repo_name_a, "orga"),
            (r_b_id, ws_b, u_b_id, repo_name_b, "orgb"),
        ):
            await s.execute(
                text(
                    "INSERT INTO repos (id, workspace_id, user_id, name, owner, platform, default_branch, open_issues, open_prs, stars, forks, "
                    "contributors, activity, ci_status, health_score, vulnerabilities, status, created_at, updated_at) "
                    "VALUES (:id, :ws, :uid_fk, :name, :owner, 'github', 'main', 0, 0, 0, 0, 0, 0.5, 'passing', 90, 0, 'active', NOW(), NOW())"
                ),
                {"id": rid, "ws": ws, "uid_fk": uid_fk, "name": name, "owner": owner},
            )
        await s.commit()

    mock_redis = AsyncMock()
    mock_redis.get.return_value = None  # worker heartbeat MISSING
    mock_redis.xadd.return_value = "1-0"
    mock_redis.publish.return_value = 0

    try:
        with patch("app.core.redis.redis_client", mock_redis):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 1. Signed GitHub push for workspace A
                gh_body = json.dumps({
                    "repository": {"full_name": f"orga/{repo_name_a}"},
                    "ref": "refs/heads/main",
                    "pusher": {"name": "e2e-pusher"},
                }).encode()
                r_gh = await client.post(
                    "/api/v1/webhooks/github",
                    content=gh_body,
                    headers={
                        "X-GitHub-Event": "push",
                        "X-Hub-Signature-256": _sign_gh(gh_body),
                        "Content-Type": "application/json",
                    },
                )
                assert r_gh.status_code == 200, r_gh.text
                gh_evt_id = r_gh.json()["event_id"]

                # 2. Signed PagerDuty incident.triggered for the same repo in workspace A
                pd_body = json.dumps({
                    "event": {
                        "id": f"pd-e2e-evt-{uid}",
                        "event_type": "incident.triggered",
                        "data": {
                            "id": f"pd-e2e-inc-{uid}",
                            "title": "E2E Outage",
                            "service": {"summary": repo_name_a},
                        },
                    }
                }).encode()
                pd_uid_a = _make_pd_uid_token(u_a_id)
                r_pd = await client.post(
                    f"/api/v1/webhooks/pagerduty?uid={pd_uid_a}",
                    content=pd_body,
                    headers={
                        "X-PagerDuty-Signature": _sign_pd(pd_body, pd_secret_a),
                        "Content-Type": "application/json",
                    },
                )
                assert r_pd.status_code == 200, r_pd.text
                pd_evt_id = r_pd.json()["event_id"]

        # Heartbeat was missing, so xadd must NOT have been called
        assert mock_redis.xadd.await_count == 0

        # Check over owner_session: both events processed=true, incident + >=1 candidate cause for A, nothing new for B
        async with owner_session() as s:
            ev_rows = (
                await s.execute(
                    text("SELECT id, processed FROM events WHERE id IN (:e1, :e2)"),
                    {"e1": gh_evt_id, "e2": pd_evt_id},
                )
            ).mappings().all()
            assert len(ev_rows) == 2, f"Expected 2 events for A, got {ev_rows}"
            assert all(r["processed"] is True for r in ev_rows), f"Not all events processed: {ev_rows}"

            inc_a_ids = (
                await s.execute(
                    text("SELECT id FROM incidents WHERE workspace_id = :ws"),
                    {"ws": ws_a},
                )
            ).scalars().all()
            assert len(inc_a_ids) >= 1, "Expected at least 1 incident for workspace A"

            cc_a_cnt = (
                await s.execute(
                    text("SELECT count(*) FROM candidate_causes WHERE workspace_id = :ws AND incident_id = :inc"),
                    {"ws": ws_a, "inc": inc_a_ids[0]},
                )
            ).scalar_one()
            assert cc_a_cnt >= 1, f"Expected at least 1 candidate cause for workspace A incident, got {cc_a_cnt}"

            for tbl in ("events", "incidents", "candidate_causes"):
                b_cnt = (
                    await s.execute(
                        text(f"SELECT count(*) FROM {tbl} WHERE workspace_id = :ws"),
                        {"ws": ws_b},
                    )
                ).scalar_one()
                assert b_cnt == 0, f"Expected 0 rows in {tbl} for workspace B, got {b_cnt}"
    finally:
        async with owner_session() as s:
            for tbl in ("candidate_causes", "alerts", "incidents", "events", "deployments", "repos", "users"):
                await s.execute(
                    text(f"DELETE FROM {tbl} WHERE workspace_id IN (:a, :b)"),
                    {"a": ws_a, "b": ws_b},
                )
            await s.execute(
                text("DELETE FROM workspaces WHERE id IN (:a, :b)"),
                {"a": ws_a, "b": ws_b},
            )
            await s.commit()
