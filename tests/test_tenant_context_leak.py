"""
Task 22: Tenant Context Leak Reproduction Tests
=================================================
Reproduces two pooled-connection leaks using the repo's get_session() and rls_bypass()
on postgres:16 as nexops_app_role (NOSUPERUSER NOBYPASSRLS) with pool_size=2, max_overflow=0,
recording pg_backend_pid() on every checkout so reuse is proven, not luck.
"""

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlmodel import select

import app.core.database as db_mod
from app.core.config import settings
from app.core.crypto import encrypt_secret, decrypt_secret
from app.core.rls import rls_bypass, set_tenant_context
from app.main import app
from app.models.repo import Repo
from app.models.user import User
from app.models.workspace import Workspace
from tests.conftest import owner_session


def _make_pool2_sessionmaker():
    pool_engine = create_async_engine(
        settings.async_database_url,
        echo=False,
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=0,
    )
    pool_sm = async_sessionmaker(
        pool_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    return pool_engine, pool_sm


@pytest.mark.asyncio
async def test_workspace_context_leaks_across_pooled_get_session_after_commit():
    """
    (a) Request 1 sets workspace A and commits via get_session().
    Subsequent checkout on the same pg_backend_pid that sets nothing must NOT
    inherit workspace A's context or see workspace A's rows.
    """
    uid = uuid.uuid4().hex[:8]
    ws_a = f"ws-leak-a-{uid}"
    repo_a = f"repo-leak-a-{uid}"

    async with owner_session() as s:
        s.add(Workspace(id=ws_a, name="Leak A", color="blue"))
        await s.flush()
        s.add(Repo(id=repo_a, workspace_id=ws_a, name=f"repo-{uid}", owner="org"))
        await s.commit()

    orig_engine = db_mod.engine
    orig_sm = db_mod.async_session
    pool_engine, pool_sm = _make_pool2_sessionmaker()
    db_mod.engine = pool_engine
    db_mod.async_session = pool_sm

    try:
        # Request 1: set workspace A and commit
        gen1 = db_mod.get_session()
        s1 = await gen1.__anext__()
        try:
            pid_1 = (await s1.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            await set_tenant_context(s1, workspace_id=ws_a)
            await s1.commit()
        finally:
            await gen1.aclose()

        # Checkout until we hit the same pg_backend_pid (pool_size=2 -> at most 3 tries)
        matched_pid = None
        leaked_ws = None
        leaked_repo_id = None
        for _ in range(4):
            gen2 = db_mod.get_session()
            s2 = await gen2.__anext__()
            try:
                pid_2 = (await s2.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                ws_val = (
                    await s2.execute(text("SELECT current_setting('nexops.current_workspace_id', true)"))
                ).scalar_one()
                res = await s2.execute(select(Repo.id).where(Repo.id == repo_a))
                row_id = res.scalars().first()
                if pid_2 == pid_1:
                    matched_pid = pid_2
                    leaked_ws = ws_val
                    leaked_repo_id = row_id
                    break
            finally:
                await gen2.aclose()

        assert matched_pid == pid_1, f"Did not reuse pg_backend_pid={pid_1} within 4 checkouts"
        assert not leaked_ws, (
            f"Workspace context leaked on pg_backend_pid={matched_pid}: "
            f"current_setting('nexops.current_workspace_id')={leaked_ws!r}"
        )
        assert leaked_repo_id is None, (
            f"Cross-tenant row leaked on pg_backend_pid={matched_pid}: saw repo {leaked_repo_id!r}"
        )
    finally:
        db_mod.engine = orig_engine
        db_mod.async_session = orig_sm
        await pool_engine.dispose()
        async with owner_session() as s:
            r = await s.get(Repo, repo_a)
            if r:
                await s.delete(r)
            w = await s.get(Workspace, ws_a)
            if w:
                await s.delete(w)
            await s.commit()


@pytest.mark.asyncio
async def test_rls_bypass_leaks_across_pooled_get_session_after_commit():
    """
    (b) Request 1 enters rls_bypass(session) and commits inside it (as in security.py).
    Subsequent checkout on the same pg_backend_pid that sets nothing must NOT
    have nexops.bypass_rls='true' or see workspace A's rows.
    """
    uid = uuid.uuid4().hex[:8]
    ws_a = f"ws-bypass-a-{uid}"
    repo_a = f"repo-bypass-a-{uid}"

    async with owner_session() as s:
        s.add(Workspace(id=ws_a, name="Bypass A", color="green"))
        await s.flush()
        s.add(Repo(id=repo_a, workspace_id=ws_a, name=f"repo-b-{uid}", owner="org"))
        await s.commit()

    orig_engine = db_mod.engine
    orig_sm = db_mod.async_session
    pool_engine, pool_sm = _make_pool2_sessionmaker()
    db_mod.engine = pool_engine
    db_mod.async_session = pool_sm

    try:
        # Request 1: commit inside rls_bypass(session)
        gen1 = db_mod.get_session()
        s1 = await gen1.__anext__()
        try:
            pid_1 = (await s1.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            async with rls_bypass(s1):
                await s1.execute(select(Workspace.id).where(Workspace.id == ws_a))
                await s1.commit()
        finally:
            await gen1.aclose()

        # Checkout until we hit the same pg_backend_pid (pool_size=2 -> at most 3 tries)
        matched_pid = None
        leaked_bypass = None
        leaked_repo_id = None
        for _ in range(4):
            gen2 = db_mod.get_session()
            s2 = await gen2.__anext__()
            try:
                pid_2 = (await s2.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                bypass_val = (
                    await s2.execute(text("SELECT current_setting('nexops.bypass_rls', true)"))
                ).scalar_one()
                res = await s2.execute(select(Repo.id).where(Repo.id == repo_a))
                row_id = res.scalars().first()
                if pid_2 == pid_1:
                    matched_pid = pid_2
                    leaked_bypass = bypass_val
                    leaked_repo_id = row_id
                    break
            finally:
                await gen2.aclose()

        assert matched_pid == pid_1, f"Did not reuse pg_backend_pid={pid_1} within 4 checkouts"
        assert leaked_bypass in (None, "", "false"), (
            f"bypass_rls leaked on pg_backend_pid={matched_pid}: "
            f"current_setting('nexops.bypass_rls')={leaked_bypass!r}"
        )
        assert leaked_repo_id is None, (
            f"Cross-tenant row leaked via bypass_rls on pg_backend_pid={matched_pid}: saw repo {leaked_repo_id!r}"
        )
    finally:
        db_mod.engine = orig_engine
        db_mod.async_session = orig_sm
        await pool_engine.dispose()
        async with owner_session() as s:
            r = await s.get(Repo, repo_a)
            if r:
                await s.delete(r)
            w = await s.get(Workspace, ws_a)
            if w:
                await s.delete(w)
            await s.commit()


@pytest.mark.asyncio
async def test_auto_sync_user_lookup_under_rls():
    """
    Worker github_auto_sync_loop runs user-ID lookup and session.get(User, uid)
    without prior workspace context; must succeed under nexops_app_role RLS.
    """
    import app.worker.stream_consumer as sc_mod

    uid = uuid.uuid4().hex[:8]
    ws_id = f"ws-autosync-{uid}"
    user_id = f"usr-autosync-{uid}"

    async with owner_session() as s:
        s.add(Workspace(id=ws_id, name="AutoSync WS", color="blue"))
        await s.flush()
        s.add(
            User(
                id=user_id,
                email=f"autosync-{uid}@test.local",
                full_name="AutoSync User",
                workspace_id=ws_id,
                github_access_token=encrypt_secret("gho_dummy_autosync"),
            )
        )
        await s.commit()

    synced_users = []
    sleep_calls = 0

    async def _fake_sleep(_seconds):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            raise asyncio.CancelledError()

    async def _fake_perform_sync(req, db_user, session):
        synced_users.append((db_user.id, db_user.workspace_id))

    try:
        with (
            patch.object(sc_mod.asyncio, "sleep", side_effect=_fake_sleep),
            patch("app.api.routes.integrations._perform_sync", side_effect=_fake_perform_sync),
        ):
            with pytest.raises(asyncio.CancelledError):
                await sc_mod.github_auto_sync_loop()

        assert (user_id, ws_id) in synced_users, (
            f"github_auto_sync_loop failed to find/sync user {(user_id, ws_id)}; synced={synced_users}"
        )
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
async def test_github_callback_saves_token_under_rls():
    """
    GET /api/v1/integrations/github/callback has no signed-in user; after verifying
    the state token, it must look up and save the user's encrypted token under RLS.
    Mocks only the external GitHub token exchange HTTP call.
    """
    from app.api.routes.integrations import _make_oauth_state

    uid = uuid.uuid4().hex[:8]
    ws_id = f"ws-ghcb-{uid}"
    user_id = f"usr-ghcb-{uid}"

    async with owner_session() as s:
        s.add(Workspace(id=ws_id, name="GH Callback WS", color="blue"))
        await s.flush()
        s.add(
            User(
                id=user_id,
                email=f"ghcb-{uid}@test.local",
                full_name="GH CB User",
                workspace_id=ws_id,
            )
        )
        await s.commit()

    state_token = _make_oauth_state(user_id)
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {"access_token": "gho_callback_secret_123"}

    try:
        with (
            patch.object(settings, "GITHUB_CLIENT_ID", "test-client-id"),
            patch.object(settings, "GITHUB_CLIENT_SECRET", "test-client-secret"),
            patch("app.api.routes.integrations.httpx.AsyncClient.post", new=AsyncMock(return_value=mock_resp)),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                res = await client.get(
                    f"/api/v1/integrations/github/callback?code=testcode&state={state_token}",
                    follow_redirects=False,
                )

        assert res.status_code in (302, 307), f"Unexpected status {res.status_code}: {res.text}"
        location = res.headers.get("location", "")
        assert "success=github_connected" in location, f"Callback failed, redirected to: {location}"

        async with owner_session() as s:
            u = await s.get(User, user_id)
            assert u is not None and u.github_access_token is not None
            assert decrypt_secret(u.github_access_token) == "gho_callback_secret_123"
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
async def test_refresh_after_commit_preserves_tenant_context():
    """
    Transaction-local set_config(..., true) alone breaks session.refresh(obj) after commit().
    With session.info + after_begin hook, refresh() after commit() must succeed.
    """
    uid = uuid.uuid4().hex[:8]
    ws_a = f"ws-ref-{uid}"
    repo_a = f"repo-ref-{uid}"

    async with owner_session() as s:
        s.add(Workspace(id=ws_a, name="Refresh WS", color="blue"))
        await s.flush()
        s.add(Repo(id=repo_a, workspace_id=ws_a, name=f"repo-ref-{uid}", owner="org"))
        await s.commit()

    try:
        gen = db_mod.get_session()
        session = await gen.__anext__()
        try:
            await set_tenant_context(session, workspace_id=ws_a)
            res = await session.execute(select(Repo).where(Repo.id == repo_a))
            repo = res.scalars().one()
            repo.stars = 42
            session.add(repo)
            await session.commit()
            await session.refresh(repo)
            assert repo.stars == 42
        finally:
            await gen.aclose()
    finally:
        async with owner_session() as s:
            r = await s.get(Repo, repo_a)
            if r:
                await s.delete(r)
            w = await s.get(Workspace, ws_a)
            if w:
                await s.delete(w)
            await s.commit()


@pytest.mark.asyncio
async def test_concurrent_two_workspace_isolation():
    """
    Concurrent requests for Workspace A and Workspace B sharing pool_size=2, max_overflow=0
    must never leak workspace context or rows between tenants.
    """
    uid = uuid.uuid4().hex[:8]
    ws_a, ws_b = f"ws-conc-a-{uid}", f"ws-conc-b-{uid}"
    repo_a, repo_b = f"repo-conc-a-{uid}", f"repo-conc-b-{uid}"

    async with owner_session() as s:
        s.add(Workspace(id=ws_a, name="Conc A", color="blue"))
        s.add(Workspace(id=ws_b, name="Conc B", color="green"))
        await s.flush()
        s.add(Repo(id=repo_a, workspace_id=ws_a, name=f"ra-{uid}", owner="org"))
        s.add(Repo(id=repo_b, workspace_id=ws_b, name=f"rb-{uid}", owner="org"))
        await s.commit()

    orig_engine = db_mod.engine
    orig_sm = db_mod.async_session
    pool_engine, pool_sm = _make_pool2_sessionmaker()
    db_mod.engine = pool_engine
    db_mod.async_session = pool_sm

    async def _worker(ws_id: str, own_repo: str, other_repo: str):
        gen = db_mod.get_session()
        s = await gen.__anext__()
        try:
            await set_tenant_context(s, workspace_id=ws_id)
            own = (await s.execute(select(Repo.id).where(Repo.id == own_repo))).scalars().first()
            other = (await s.execute(select(Repo.id).where(Repo.id == other_repo))).scalars().first()
            assert own == own_repo
            assert other is None
            await s.commit()
        finally:
            await gen.aclose()

    try:
        tasks = [
            _worker(ws_a if i % 2 == 0 else ws_b, repo_a if i % 2 == 0 else repo_b, repo_b if i % 2 == 0 else repo_a)
            for i in range(20)
        ]
        await asyncio.gather(*tasks)
    finally:
        db_mod.engine = orig_engine
        db_mod.async_session = orig_sm
        await pool_engine.dispose()
        async with owner_session() as s:
            for rid in (repo_a, repo_b):
                r = await s.get(Repo, rid)
                if r:
                    await s.delete(r)
            for wid in (ws_a, ws_b):
                w = await s.get(Workspace, wid)
                if w:
                    await s.delete(w)
            await s.commit()
