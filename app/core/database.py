"""
NexOps Database Engine
Async PostgreSQL connection pool using SQLModel + SQLAlchemy async.
"""

from typing import AsyncGenerator
import logging
from sqlmodel import SQLModel
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from app.core.config import settings
import app.core.rls  # noqa: F401  # Registers after_begin tenant-context listener

logger = logging.getLogger("nexops.database")

import ssl as ssl_module

# Build connect_args for asyncpg (SSL handled here, not in URL)
connect_args = {}
if settings.requires_ssl:
    connect_args["ssl"] = True

# Async engine for Neon serverless PostgreSQL with connection pooling
engine = create_async_engine(
    settings.async_database_url,
    echo=False,  # Set to False to keep terminal logs clean and short
    pool_pre_ping=True,
    connect_args=connect_args,
    pool_size=10,  # Maintain 10 connections
    max_overflow=30,  # Cap at 30 overflow connections (max 40 total, safe for local Postgres limit 100)
    pool_timeout=60,  # Wait up to 60s during concurrent bursts
    pool_recycle=3600,  # Recycle connections after 1 hour
)

# Session factory
async_session = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def init_db():
    """Verify database connectivity on startup. Schema DDL is managed exclusively by Alembic."""
    from sqlalchemy import text
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """Dependency injection: yields an async DB session per request."""
    async with async_session() as session:
        yield session

