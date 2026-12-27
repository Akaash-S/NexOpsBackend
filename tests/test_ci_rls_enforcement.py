"""
CI Row-Level Security (RLS) Enforcement Guard Tests
===================================================
1. Verifies the test database role is NOSUPERUSER and NOBYPASSRLS.
2. Verifies RLS blocks cross-workspace reads and writes when queried as the app role
   with transaction-local set_config(..., true), using owner connection for seeding/cleanup.
"""

import os
import uuid
import pytest
import asyncpg
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.core.database import async_session


def _owner_dsn() -> str:
    url = os.environ.get("LOCAL_MIGRATION_DATABASE_URL")
    if not url:
        raise RuntimeError("LOCAL_MIGRATION_DATABASE_URL must be set for owner-seeded RLS guard test.")
    return url.replace("+asyncpg", "").split("?")[0]


@pytest.mark.asyncio
async def test_ci_role_is_not_superuser_or_bypassrls():
    """Guard 1: Fails if the test database role has SUPERUSER or BYPASSRLS."""
    async with async_session() as session:
        res = await session.execute(
            text("SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
        )
        row = res.mappings().one()
        assert row["rolsuper"] is False, f"Role {row['current_user']} must have rolsuper=False"
        assert row["rolbypassrls"] is False, f"Role {row['current_user']} must have rolbypassrls=False"


@pytest.mark.asyncio
async def test_rls_blocks_cross_workspace_reads_and_writes():
    """
    Guard 2: Seeds two workspaces over the owner connection, queries as the app role
    with transaction-local set_config(..., true), and verifies cross-tenant reads
    return None and cross-tenant writes raise ProgrammingError (RLS violation).
    """
    uid = uuid.uuid4().hex[:8]
    ws_a = f"ws-rls-a-{uid}"
    ws_b = f"ws-rls-b-{uid}"
    repo_a = f"repo-rls-a-{uid}"
    repo_b = f"repo-rls-b-{uid}"

    owner_conn = await asyncpg.connect(_owner_dsn())
    try:
        await owner_conn.execute(
            "INSERT INTO workspaces (id, name, color, provider, status, show_extended_navigation, created_at, updated_at) "
            "VALUES ($1, 'RLS A', 'blue', 'custom', 'connected', false, NOW(), NOW()), "
            "       ($2, 'RLS B', 'green', 'custom', 'connected', false, NOW(), NOW())",
            ws_a, ws_b,
        )
        await owner_conn.execute(
            "INSERT INTO repos (id, workspace_id, name, platform, default_branch, open_issues, open_prs, stars, forks, contributors, activity, ci_status, health_score, vulnerabilities, created_at, updated_at) "
            "VALUES ($1, $2, $3, 'github', 'main', 0, 0, 0, 0, 0, 50.0, 'unknown', 100.0, 0, NOW(), NOW()), "
            "       ($4, $5, $6, 'github', 'main', 0, 0, 0, 0, 0, 50.0, 'unknown', 100.0, 0, NOW(), NOW())",
            repo_a, ws_a, f"svc-a-{uid}", repo_b, ws_b, f"svc-b-{uid}",
        )
    except Exception:
        await owner_conn.execute("DELETE FROM workspaces WHERE id IN ($1, $2)", ws_a, ws_b)
        raise
    finally:
        await owner_conn.close()

    try:
        # 1. Read test as app role scoped to ws_a (transaction-local)
        async with async_session() as session:
            async with session.begin():
                await session.execute(
                    text("SELECT set_config('nexops.current_workspace_id', :ws, true), set_config('nexops.bypass_rls', 'false', true)"),
                    {"ws": ws_a},
                )
                own_repo = (await session.execute(text("SELECT id, workspace_id FROM repos WHERE id = :id"), {"id": repo_a})).mappings().first()
                other_repo = (await session.execute(text("SELECT id, workspace_id FROM repos WHERE id = :id"), {"id": repo_b})).mappings().first()
                assert own_repo is not None and own_repo["workspace_id"] == ws_a
                assert other_repo is None, f"RLS leak: workspace {ws_a} read repo {repo_b} from {ws_b}!"

        # 2. Cross-tenant write test as app role scoped to ws_a attempting insert into ws_b
        async with async_session() as session:
            with pytest.raises(ProgrammingError, match="row-level security policy"):
                async with session.begin():
                    await session.execute(
                        text("SELECT set_config('nexops.current_workspace_id', :ws, true), set_config('nexops.bypass_rls', 'false', true)"),
                        {"ws": ws_a},
                    )
                    await session.execute(
                        text(
                            "INSERT INTO repos (id, workspace_id, name, platform, default_branch, open_issues, open_prs, stars, forks, contributors, activity, ci_status, health_score, vulnerabilities, created_at, updated_at) "
                            "VALUES (:id, :ws, :name, 'github', 'main', 0, 0, 0, 0, 0, 50.0, 'unknown', 100.0, 0, NOW(), NOW())"
                        ),
                        {"id": f"repo-forged-{uid}", "ws": ws_b, "name": f"forged-{uid}"},
                    )
    finally:
        cleanup_conn = await asyncpg.connect(_owner_dsn())
        try:
            await cleanup_conn.execute("DELETE FROM repos WHERE id IN ($1, $2, $3)", repo_a, repo_b, f"repo-forged-{uid}")
            await cleanup_conn.execute("DELETE FROM workspaces WHERE id IN ($1, $2)", ws_a, ws_b)
        finally:
            await cleanup_conn.close()

        # Independent query verifying 0 residue
        verify_conn = await asyncpg.connect(_owner_dsn())
        try:
            rem_repos = await verify_conn.fetchval("SELECT count(*) FROM repos WHERE id IN ($1, $2, $3)", repo_a, repo_b, f"repo-forged-{uid}")
            rem_ws = await verify_conn.fetchval("SELECT count(*) FROM workspaces WHERE id IN ($1, $2)", ws_a, ws_b)
            assert rem_repos == 0 and rem_ws == 0, f"Cleanup residue: repos={rem_repos}, ws={rem_ws}"
        finally:
            await verify_conn.close()
