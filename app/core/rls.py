"""
NexOps RLS Security Utilities

Provides:
1. Session-scoped tenant context stored in `session.info` and applied at the
   start of EVERY PostgreSQL transaction via an `after_begin` hook using
   transaction-local `set_config(..., true)`.
2. A guaranteed-safe `rls_bypass(session)` context manager that flushes pending
   writes on success before restoring the previous `bypass_rls` state, and
   restores `session.info` even when an exception aborts the transaction.
"""

from contextlib import asynccontextmanager
from typing import Optional
import logging

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

logger = logging.getLogger("nexops.security")

TENANT_CONTEXT_KEY = "nexops_tenant_context"


@event.listens_for(Session, "after_begin")
def _apply_tenant_context_after_begin(session: Session, transaction, connection) -> None:
    """Apply transaction-local RLS GUCs from session.info on every new PostgreSQL transaction."""
    if connection.dialect.name != "postgresql":
        return
    ctx = session.info.get(TENANT_CONTEXT_KEY) or {}
    ws_id = ctx.get("workspace_id") or ""
    user_id = ctx.get("user_id") or ""
    bypass_rls = ctx.get("bypass_rls") or "false"
    connection.execute(
        text(
            "SELECT set_config('nexops.current_workspace_id', :ws_id, true), "
            "set_config('nexops.current_user_id', :user_id, true), "
            "set_config('nexops.bypass_rls', :bypass_rls, true)"
        ),
        {"ws_id": ws_id, "user_id": user_id, "bypass_rls": bypass_rls},
    )


async def set_tenant_context(
    session: AsyncSession,
    workspace_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> None:
    """
    Store tenant context in `session.info` and apply it immediately as
    transaction-local GUCs (`is_local=true`) if a transaction is active.
    """
    if not isinstance(getattr(session, "info", None), dict):
        await session.execute(
            text(
                "SELECT set_config('nexops.current_workspace_id', :ws_id, true), "
                "set_config('nexops.current_user_id', :user_id, true), "
                "set_config('nexops.bypass_rls', :bypass_rls, true)"
            ),
            {"ws_id": workspace_id or "", "user_id": user_id or "", "bypass_rls": "false"},
        )
        return
    prev = dict(session.info.get(TENANT_CONTEXT_KEY) or {})
    new_ws = workspace_id if workspace_id is not None else (prev.get("workspace_id") or "")
    new_user = user_id if user_id is not None else (prev.get("user_id") or "")
    bypass_rls = prev.get("bypass_rls") or "false"
    session.info[TENANT_CONTEXT_KEY] = {
        "workspace_id": new_ws,
        "user_id": new_user,
        "bypass_rls": bypass_rls,
    }
    if session.in_transaction():
        await session.execute(
            text(
                "SELECT set_config('nexops.current_workspace_id', :ws_id, true), "
                "set_config('nexops.current_user_id', :user_id, true), "
                "set_config('nexops.bypass_rls', :bypass_rls, true)"
            ),
            {"ws_id": new_ws, "user_id": new_user, "bypass_rls": bypass_rls},
        )


@asynccontextmanager
async def rls_bypass(session: AsyncSession):
    """
    Async context manager that enables RLS bypass for the duration of the block.
    Flushes pending writes on success BEFORE restoring the previous `bypass_rls`
    state, and always restores `session.info` (and the local GUC if the transaction
    is still active) in `finally`.
    """
    has_dict_info = isinstance(getattr(session, "info", None), dict)
    prev_ctx = dict(session.info.get(TENANT_CONTEXT_KEY) or {}) if has_dict_info else {}
    prev_bypass = prev_ctx.get("bypass_rls") or "false"
    if has_dict_info:
        session.info[TENANT_CONTEXT_KEY] = {**prev_ctx, "bypass_rls": "true"}

    if not has_dict_info or session.in_transaction():
        await session.execute(text("SELECT set_config('nexops.bypass_rls', 'true', true)"))
    logger.debug("RLS bypass ENABLED")

    try:
        yield
        # Flush pending writes while bypass is still enabled before restoring old value
        if has_dict_info and session.in_transaction():
            sync_tx = session.sync_session.get_transaction()
            if sync_tx is not None and sync_tx.is_active:
                await session.flush()
    finally:
        if has_dict_info:
            cur_ctx = dict(session.info.get(TENANT_CONTEXT_KEY) or {})
            cur_ctx["bypass_rls"] = prev_bypass
            session.info[TENANT_CONTEXT_KEY] = cur_ctx

        try:
            if not has_dict_info:
                await session.execute(
                    text("SELECT set_config('nexops.bypass_rls', :prev_bypass, true)"),
                    {"prev_bypass": prev_bypass},
                )
            elif session.in_transaction():
                sync_tx = session.sync_session.get_transaction()
                if sync_tx is not None and sync_tx.is_active:
                    await session.execute(
                        text("SELECT set_config('nexops.bypass_rls', :prev_bypass, true)"),
                        {"prev_bypass": prev_bypass},
                    )
            logger.debug("RLS bypass RESTORED to %s", prev_bypass)
        except Exception as reset_err:
            logger.warning(f"RLS bypass SQL restore skipped (transaction inactive/aborted): {reset_err}")
