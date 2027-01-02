"""
Topology Isolation & CandidateCause Regression Test
===================================================
Verifies GET /api/v1/dependencies/topology executes get_noisy_rules() without
NameError: name 'CandidateCause' is not defined, returns the caller's workspace
topology, and excludes other workspaces' repos and dependencies under RLS.
"""

import uuid
import httpx
import pytest
from fastapi import Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_session
from app.core.rls import set_tenant_context
from app.core.security import get_current_user
from app.main import app
from app.models.user import User
from tests.conftest import owner_session


@pytest.mark.asyncio
async def test_topology_runs_and_isolates_workspaces():
    uid = uuid.uuid4().hex[:8]
    ws_a, ws_b = f"ws-topo-a-{uid}", f"ws-topo-b-{uid}"
    u_a_id, u_b_id = f"usr-topo-a-{uid}", f"usr-topo-b-{uid}"
    r_a1, r_a2 = f"repo-topo-a1-{uid}", f"repo-topo-a2-{uid}"
    r_b1, r_b2 = f"repo-topo-b1-{uid}", f"repo-topo-b2-{uid}"
    dep_a, dep_b = f"dep-topo-a-{uid}", f"dep-topo-b-{uid}"
    alt_a, alt_b = f"alt-topo-a-{uid}", f"alt-topo-b-{uid}"

    async with owner_session() as s:
        for ws in (ws_a, ws_b):
            await s.execute(
                text(
                    "INSERT INTO workspaces (id, name, color, provider, status, show_extended_navigation, created_at, updated_at) "
                    "VALUES (:id, :name, 'blue', 'custom', 'connected', true, NOW(), NOW())"
                ),
                {"id": ws, "name": ws},
            )
        for u_id, ws, em in ((u_a_id, ws_a, f"ta-{uid}@test.local"), (u_b_id, ws_b, f"tb-{uid}@test.local")):
            await s.execute(
                text(
                    "INSERT INTO users (id, email, full_name, role, workspace_id, email_verified, onboarding_completed, preferences, created_at, updated_at) "
                    "VALUES (:id, :em, 'Topo User', 'member', :ws, true, false, '{}', NOW(), NOW())"
                ),
                {"id": u_id, "em": em, "ws": ws},
            )
        for rid, ws, uid_fk, name in (
            (r_a1, ws_a, u_a_id, f"alpha-1-{uid}"),
            (r_a2, ws_a, u_a_id, f"alpha-2-{uid}"),
            (r_b1, ws_b, u_b_id, f"beta-1-{uid}"),
            (r_b2, ws_b, u_b_id, f"beta-2-{uid}"),
        ):
            await s.execute(
                text(
                    "INSERT INTO repos (id, workspace_id, user_id, name, owner, platform, default_branch, open_issues, open_prs, stars, forks, "
                    "contributors, activity, ci_status, health_score, vulnerabilities, status, created_at, updated_at) "
                    "VALUES (:id, :ws, :uid_fk, :name, 'org', 'github', 'main', 0, 0, 0, 0, 0, 0.5, 'passing', 90, 0, 'active', NOW(), NOW())"
                ),
                {"id": rid, "ws": ws, "uid_fk": uid_fk, "name": name},
            )
        for did, ws, src, tgt in ((dep_a, ws_a, r_a1, r_a2), (dep_b, ws_b, r_b1, r_b2)):
            await s.execute(
                text(
                    "INSERT INTO dependencies (id, workspace_id, source_repo_id, target_repo_id, type, label, created_at) "
                    "VALUES (:id, :ws, :src, :tgt, 'runtime', 'uses', NOW())"
                ),
                {"id": did, "ws": ws, "src": src, "tgt": tgt},
            )
        for aid, ws, rid in ((alt_a, ws_a, r_a1), (alt_b, ws_b, r_b1)):
            await s.execute(
                text(
                    "INSERT INTO alerts (id, workspace_id, repo_id, category, severity, title, message, resolved, acknowledged, created_at) "
                    "VALUES (:id, :ws, :rid, 'ci', 'high', 'Noisy Build', 'msg', false, false, NOW())"
                ),
                {"id": aid, "ws": ws, "rid": rid},
            )
        await s.commit()

    user_a = User(id=u_a_id, email=f"ta-{uid}@test.local", full_name="Topo User", workspace_id=ws_a, email_verified=True)

    async def _override_user_a(session: AsyncSession = Depends(get_session)):
        await set_tenant_context(session, workspace_id=ws_a, user_id=u_a_id)
        return user_a

    app.dependency_overrides[get_current_user] = _override_user_a

    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await client.get("/api/v1/dependencies/topology")
        assert res.status_code == 200, f"Expected 200, got {res.status_code}: {res.text}"
        body = res.text
        assert r_a1 in body and r_a2 in body, "Own workspace repos missing from topology"
        assert r_b1 not in body and r_b2 not in body, "Other workspace repos leaked into topology"
        assert dep_b not in body, "Other workspace dependency leaked into topology"
    finally:
        app.dependency_overrides.clear()
        async with owner_session() as s:
            for tbl in ("alerts", "dependencies", "repos", "users"):
                await s.execute(
                    text(f"DELETE FROM {tbl} WHERE workspace_id IN (:a, :b)"),
                    {"a": ws_a, "b": ws_b},
                )
            await s.execute(
                text("DELETE FROM workspaces WHERE id IN (:a, :b)"),
                {"a": ws_a, "b": ws_b},
            )
            await s.commit()
