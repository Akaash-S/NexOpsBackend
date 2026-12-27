"""
Guard test verifying GET /api/v1/repos/{repo_id}/tree and
GET /api/v1/repos/{repo_id}/files/{path} are completely removed.
"""

import pytest
from httpx import AsyncClient, ASGITransport
from app.main import app


def test_repo_tree_and_files_routes_not_registered():
    """Neither /tree nor /files/{path} may be registered in FastAPI app.routes."""
    registered_paths = {getattr(r, "path", "") for r in app.routes}
    assert "/api/v1/repos/{repo_id}/tree" not in registered_paths
    assert "/api/v1/repos/{repo_id}/files/{path:path}" not in registered_paths


@pytest.mark.asyncio
async def test_repo_tree_and_files_endpoints_return_404():
    """Both removed endpoints must return HTTP 404."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_tree = await client.get("/api/v1/repos/test-repo-id/tree")
        r_file = await client.get("/api/v1/repos/test-repo-id/files/README.md")
    assert r_tree.status_code == 404, f"Expected 404 for /tree, got {r_tree.status_code}: {r_tree.text}"
    assert r_file.status_code == 404, f"Expected 404 for /files, got {r_file.status_code}: {r_file.text}"
