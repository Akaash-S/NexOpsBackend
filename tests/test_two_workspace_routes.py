"""
Task 25: Two-Workspace Route & Persistence Isolation Test
=========================================================
Seeds two workspaces (A and B) over owner_session() and verifies as nexops_app_role
(with NO test-side rls_bypass) that:
1. Core read/write routes return Workspace A's own rows and block Workspace B's IDs.
2. Repo sync (with GitHub API mocked) actually writes the synced Repo row to the DB.
3. GitHub webhook and PagerDuty webhook actually write Event rows to the DB.
4. Append-only feedback ledger denies UPDATE/DELETE and alembic_version denies writes.
"""

import hashlib
import hmac
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.integrations import _make_pd_uid_token
from app.core.config import settings
from app.core.crypto import encrypt_secret
from app.core.database import async_session, get_session
from app.core.rls import set_tenant_context
from app.core.security import get_current_user
from app.main import app
from app.models.user import User
from tests.conftest import owner_session


def _sign_gh(body: bytes) -> str:
    return "sha256=" + hmac.new(settings.GITHUB_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()


def _sign_pd(body: bytes, secret: str) -> str:
    return "v1=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@pytest.mark.asyncio
async def test_two_workspace_routes_sync_and_webhooks_persist():
    uid = uuid.uuid4().hex[:8]
    ws_a, ws_b = f"ws-2w-a-{uid}", f"ws-2w-b-{uid}"
    u_a_id, u_b_id = f"usr-2w-a-{uid}", f"usr-2w-b-{uid}"
    r_a_id, r_b_id = f"repo-2w-a-{uid}", f"repo-2w-b-{uid}"
    alt_a_id, alt_b_id = f"alt-2w-a-{uid}", f"alt-2w-b-{uid}"
    inc_a_id, inc_b_id = f"inc-2w-a-{uid}", f"inc-2w-b-{uid}"
    cc_a_id, cc_b_id = f"cc-2w-a-{uid}", f"cc-2w-b-{uid}"
    evt_a_id, evt_b_id = f"evt-2w-a-{uid}", f"evt-2w-b-{uid}"
    pd_secret_a, pd_secret_b = f"pd-2w-a-{uid}", f"pd-2w-b-{uid}"
    repo_name_a, repo_name_b = f"svc-2w-a-{uid}", f"svc-2w-b-{uid}"
    synced_repo_name = f"synced-2w-{uid}"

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
            (u_a_id, ws_a, f"2wa-{uid}@test.local", pd_secret_a),
            (u_b_id, ws_b, f"2wb-{uid}@test.local", pd_secret_b),
        ):
            await s.execute(
                text(
                    "INSERT INTO users (id, email, full_name, role, workspace_id, email_verified, onboarding_completed, preferences, "
                    "github_access_token, pagerduty_access_token, pagerduty_webhook_secret, pagerduty_webhook_subscription_id, created_at, updated_at) "
                    "VALUES (:id, :em, 'TwoWS User', 'member', :ws, true, false, '{}', :gh, :pd_tok, :pd_sec, 'sub-1', NOW(), NOW())"
                ),
                {
                    "id": u_id,
                    "em": em,
                    "ws": ws,
                    "gh": encrypt_secret("gho_fake_token"),
                    "pd_tok": encrypt_secret("pd_fake_token"),
                    "pd_sec": encrypt_secret(pd_sec),
                },
            )
            await s.execute(
                text(
                    "INSERT INTO workspace_acknowledgments (id, workspace_id, user_id, terms_version, acknowledged_at) "
                    "VALUES (:id, :ws, :u_id, 'v1.0', NOW())"
                ),
                {"id": f"ack-{u_id}", "ws": ws, "u_id": u_id},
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
        for eid, ws, rid in ((evt_a_id, ws_a, r_a_id), (evt_b_id, ws_b, r_b_id)):
            await s.execute(
                text(
                    "INSERT INTO events (id, workspace_id, repo_id, type, source, message, severity, processed, payload, created_at) "
                    "VALUES (:id, :ws, :rid, 'push', 'github', 'seed', 'info', false, '{}', NOW())"
                ),
                {"id": eid, "ws": ws, "rid": rid},
            )
        for aid, ws, rid in ((alt_a_id, ws_a, r_a_id), (alt_b_id, ws_b, r_b_id)):
            await s.execute(
                text(
                    "INSERT INTO alerts (id, workspace_id, repo_id, category, severity, title, message, resolved, acknowledged, created_at) "
                    "VALUES (:id, :ws, :rid, 'ci', 'high', 'Seed Alert', 'msg', false, false, NOW())"
                ),
                {"id": aid, "ws": ws, "rid": rid},
            )
        for iid, ws, rid in ((inc_a_id, ws_a, r_a_id), (inc_b_id, ws_b, r_b_id)):
            await s.execute(
                text(
                    "INSERT INTO incidents (id, workspace_id, root_cause_repo_id, title, severity, status, impacted_repos, affected_users, started_at, created_at, updated_at) "
                    "VALUES (:id, :ws, :rid, 'Seed Inc', 'critical', 'open', '[]', 0, NOW(), NOW(), NOW())"
                ),
                {"id": iid, "ws": ws, "rid": rid},
            )
        for cid, ws, iid, rid, eid in (
            (cc_a_id, ws_a, inc_a_id, r_a_id, evt_a_id),
            (cc_b_id, ws_b, inc_b_id, r_b_id, evt_b_id),
        ):
            await s.execute(
                text(
                    "INSERT INTO candidate_causes (id, workspace_id, incident_id, repo_id, event_id, score, reason, created_at, updated_at) "
                    "VALUES (:id, :ws, :iid, :rid, :eid, 75.0, '[\"same repo\"]', NOW(), NOW())"
                ),
                {"id": cid, "ws": ws, "iid": iid, "rid": rid, "eid": eid},
            )
        await s.commit()

    user_a = User(
        id=u_a_id,
        email=f"2wa-{uid}@test.local",
        full_name="TwoWS User",
        workspace_id=ws_a,
        email_verified=True,
        github_access_token=encrypt_secret("gho_fake_token"),
    )

    async def _override_user_a(session: AsyncSession = Depends(get_session)):
        await set_tenant_context(session, workspace_id=ws_a, user_id=u_a_id)
        return user_a

    app.dependency_overrides[get_current_user] = _override_user_a

    fake_gh_repos = [
        {
            "id": 9990001,
            "name": synced_repo_name,
            "owner": {"login": "orga"},
            "full_name": f"orga/{synced_repo_name}",
            "default_branch": "main",
            "open_issues_count": 0,
            "stargazers_count": 1,
            "forks_count": 0,
            "language": "Python",
            "private": False,
        }
    ]
    mock_redis = AsyncMock()
    mock_redis.get.return_value = "2026-12-30T00:00:00"
    mock_redis.xadd.return_value = "1-0"

    try:
        with (
            patch("app.core.redis.redis_client", mock_redis),
            patch("app.services.vcs_service.VCService.fetch_github_repos", new=AsyncMock(return_value=fake_gh_repos)),
            patch("app.services.vcs_service.VCService.fetch_github_deployments", new=AsyncMock(return_value=[])),
            patch("app.services.vcs_service.VCService.register_github_webhook", new=AsyncMock(return_value=True)),
            patch("app.api.routes.events._run_automation", new=AsyncMock()),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 1. Core list & detail isolation
                for path, own_id, other_id in (
                    ("/api/v1/repos", r_a_id, r_b_id),
                    ("/api/v1/alerts", alt_a_id, alt_b_id),
                    ("/api/v1/events", evt_a_id, evt_b_id),
                    ("/api/v1/incidents", inc_a_id, inc_b_id),
                ):
                    r = await client.get(path)
                    assert r.status_code == 200, f"{path}: {r.status_code}"
                    assert own_id in r.text and other_id not in r.text

                assert (await client.get(f"/api/v1/repos/{r_b_id}")).status_code == 404
                assert (await client.get(f"/api/v1/incidents/{inc_b_id}")).status_code == 404
                assert (await client.patch(f"/api/v1/alerts/{alt_b_id}/resolve")).status_code == 404
                assert (await client.post(f"/api/v1/incidents/{inc_a_id}/feedback", json={"candidate_cause_id": cc_a_id, "confirmed": True})).status_code == 200
                assert (await client.post(f"/api/v1/incidents/{inc_b_id}/feedback", json={"candidate_cause_id": cc_b_id, "confirmed": True})).status_code == 404

                # 2. Repo sync (GitHub calls mocked) -> persists new repo row in DB
                r_sync = await client.post(
                    "/api/v1/integrations/sync",
                    json={"provider": "github", "token": "use_stored_token", "workspaceId": ws_a},
                )
                assert r_sync.status_code == 200, r_sync.text

                # 3. GitHub webhook -> persists new Event row in DB
                gh_body = json.dumps({
                    "repository": {"full_name": f"orga/{repo_name_a}"},
                    "ref": "refs/heads/main",
                    "pusher": {"name": "tester"},
                }).encode()
                r_gh = await client.post(
                    "/api/v1/webhooks/github",
                    content=gh_body,
                    headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": _sign_gh(gh_body), "Content-Type": "application/json"},
                )
                assert r_gh.status_code == 200, r_gh.text
                gh_evt_id = r_gh.json()["event_id"]

                # 4. PagerDuty webhook -> persists new Event row in DB
                pd_body = json.dumps({
                    "event": {
                        "id": f"pd-2w-evt-{uid}",
                        "event_type": "incident.triggered",
                        "data": {"id": f"pd-2w-inc-{uid}", "title": "Outage", "service": {"summary": repo_name_a}},
                    }
                }).encode()
                pd_uid_a = _make_pd_uid_token(u_a_id)
                r_pd = await client.post(
                    f"/api/v1/webhooks/pagerduty?uid={pd_uid_a}",
                    content=pd_body,
                    headers={"X-PagerDuty-Signature": _sign_pd(pd_body, pd_secret_a), "Content-Type": "application/json"},
                )
                assert r_pd.status_code == 200, r_pd.text
                pd_evt_id = r_pd.json()["event_id"]

        # Verify in DB that sync and both webhooks wrote rows to Workspace A only
        async with owner_session() as s:
            synced_cnt = (await s.execute(
                text("SELECT count(*) FROM repos WHERE workspace_id = :ws AND name = :name"),
                {"ws": ws_a, "name": synced_repo_name},
            )).scalar_one()
            assert synced_cnt == 1, f"Expected synced repo row in DB, got {synced_cnt}"

            wh_cnt = (await s.execute(
                text("SELECT count(*) FROM events WHERE workspace_id = :ws AND id IN (:e1, :e2)"),
                {"ws": ws_a, "e1": gh_evt_id, "e2": pd_evt_id},
            )).scalar_one()
            assert wh_cnt == 2, f"Expected 2 webhook event rows in DB, got {wh_cnt}"

        # Verify append-only feedback ledger and read-only alembic_version as app role
        async with async_session() as s:
            with pytest.raises(ProgrammingError):
                await s.execute(text("UPDATE candidate_cause_feedback_logs SET confirmed = false"))
            await s.rollback()
            with pytest.raises(ProgrammingError):
                await s.execute(text("DELETE FROM candidate_cause_feedback_logs"))
            await s.rollback()
            with pytest.raises(ProgrammingError):
                await s.execute(text("UPDATE alembic_version SET version_num = 'x'"))
            await s.rollback()
    finally:
        app.dependency_overrides.clear()
        async with owner_session() as s:
            for tbl in ("candidate_cause_feedback_logs", "workspace_acknowledgments", "candidate_causes", "alerts", "incidents", "events", "deployments", "repos", "users"):
                await s.execute(text(f"DELETE FROM {tbl} WHERE workspace_id IN (:a, :b)"), {"a": ws_a, "b": ws_b})
            await s.execute(text("DELETE FROM workspaces WHERE id IN (:a, :b)"), {"a": ws_a, "b": ws_b})
            await s.commit()
