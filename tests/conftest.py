"""
Pytest global configuration and fixtures.
Ensures session/test event loop safety and connection pool cleanup across async tests.
"""

import os
from contextlib import asynccontextmanager
import pytest
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool
from app.core.database import engine
from app.core import redis as app_redis


@asynccontextmanager
async def owner_session():
    """Yield an AsyncSession connected as the table owner (LOCAL_MIGRATION_DATABASE_URL) for test seeding/cleanup."""
    url = os.environ.get("LOCAL_MIGRATION_DATABASE_URL")
    if not url:
        raise RuntimeError("LOCAL_MIGRATION_DATABASE_URL must be set for owner test seeding/cleanup.")
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    url = url.split("?")[0]
    owner_engine = create_async_engine(url, poolclass=NullPool)
    factory = async_sessionmaker(owner_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await owner_engine.dispose()


@pytest.fixture(autouse=True)
async def dispose_connection_pools():
    """Dispose SQLAlchemy engine and Redis connection pools after every test to prevent loop leaks."""
    yield
    await engine.dispose()
    if app_redis.redis_client:
        try:
            await app_redis.redis_client.aclose()
        except Exception:
            pass
