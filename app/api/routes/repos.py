"""
Repository Routes
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional, List
from sqlmodel import select, or_

from app.core.database import get_session
from app.models.repo import Repo
from app.models.user import User
from app.schemas.repo_schema import RepoCreate, RepoUpdate, RepoResponse
from app.services import repo_service
from app.core.security import get_current_user

router = APIRouter(prefix="/repos", tags=["Repositories"])


@router.get("", response_model=List[RepoResponse])
async def list_repos(
    workspace_id: Optional[str] = Query(None),
    cluster_id: Optional[str] = Query(None),
    platform: Optional[str] = Query(None, pattern="^(github|gitlab|bitbucket)$"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """List repositories, strictly scoped to the authenticated user's workspace."""
    if not user.workspace_id:
        return []

    actual_limit = 50 if hasattr(limit, "default") else limit
    actual_offset = 0 if hasattr(offset, "default") else offset
    actual_cluster = None if hasattr(cluster_id, "default") else cluster_id
    actual_platform = None if hasattr(platform, "default") else platform

    return await repo_service.get_repos(
        session,
        workspace_id=user.workspace_id,
        cluster_id=actual_cluster,
        platform=actual_platform,
        limit=actual_limit,
        offset=actual_offset,
    )


@router.get("/search", response_model=List[RepoResponse])
async def search_repos(
    q: str = Query(..., min_length=1),
    limit: int = Query(20, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Search repositories by name, description, or language, strictly scoped to the authenticated user's workspace."""
    if not user.workspace_id:
        return []
    actual_limit = 20 if hasattr(limit, "default") else limit
    search_term = f"%{q}%"
    query = select(Repo).where(
        Repo.workspace_id == user.workspace_id,
        or_(
            Repo.name.ilike(search_term),
            Repo.description.ilike(search_term),
            Repo.language.ilike(search_term),
            Repo.platform.ilike(search_term)
        )
    ).limit(actual_limit)
    
    result = await session.execute(query)
    return list(result.scalars().all())


@router.get("/{repo_id}", response_model=RepoResponse)
async def get_repo(
    repo_id: str,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Get a single repository by ID, verifying user workspace ownership."""
    if not user.workspace_id:
        raise HTTPException(status_code=404, detail="Repository not found")
    repo = await repo_service.get_repo_by_id(session, repo_id)
    if not repo or repo.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="Repository not found")
    return repo


@router.post("", response_model=RepoResponse, status_code=201)
async def create_repo(
    data: RepoCreate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Register a new repository to track, owned by the current user's workspace."""
    if not user.workspace_id:
        raise HTTPException(status_code=403, detail="Workspace membership required to register repository")
    repo = Repo(
        name=data.name,
        platform=data.platform,
        description=data.description,
        language=data.language,
        default_branch=data.default_branch,
        user_id=user.id,
        workspace_id=user.workspace_id,
    )
    session.add(repo)
    await session.commit()
    await session.refresh(repo)
    return repo


@router.patch("/{repo_id}", response_model=RepoResponse)
async def update_repo(
    repo_id: str,
    data: RepoUpdate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Update repository details, verifying user workspace ownership."""
    if not user.workspace_id:
        raise HTTPException(status_code=404, detail="Repository not found")
    old_repo = await repo_service.get_repo_by_id(session, repo_id)
    if not old_repo or old_repo.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="Repository not found")
    
    repo = await repo_service.update_repo(session, repo_id, data)
    return repo


@router.get("/{repo_id}/blast-radius")
async def get_repo_blast_radius(
    repo_id: str,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Calculate repository blast radius and risk score, verifying user workspace ownership."""
    if not user.workspace_id:
        raise HTTPException(status_code=404, detail="Repository not found")
    repo = await repo_service.get_repo_by_id(session, repo_id)
    if not repo or repo.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="Repository not found")
    from app.services.impact_service import calculate_blast_radius
    return await calculate_blast_radius(session, repo_id)
