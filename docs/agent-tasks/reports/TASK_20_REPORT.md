# Task 20 Report — Remove `/repos/{repo_id}/tree` and `/repos/{repo_id}/files/{path}`

**Branch:** `task-20-remove-repo-file-routes`  
**Base Commit:** `458e892b313931d45add48c4b039fded37a46fe2` (`main`)

---

## 0. Preflight

- **Branch:** `task-20-remove-repo-file-routes` (cut from `main`) `[MEASURED]`
- **Base Commit (`main`):** `458e892b313931d45add48c4b039fded37a46fe2` `[MEASURED]`
- **Database Host:** `127.0.0.1:5432` (`nexops_dev`, local Docker Postgres; Redis `127.0.0.1:6380`) `[MEASURED]`
- **Clean Tree:** Clean on `main` before edits `[MEASURED]`

---

## 1. Diff

```text
 app/api/routes/repos.py              | 96 ---------------------------------------------
 app/services/vcs_service.py          | 19 ---------
 tests/test_remove_repo_file_routes.py| 27 +++++++++++++
 3 files changed, 27 insertions(+), 115 deletions(-)
```

- `app/api/routes/repos.py`: Removed `get_repo_tree` (`@router.get("/{repo_id}/tree")`), `get_file_content` (`@router.get("/{repo_id}/files/{path:path}")`), and unused imports (`vcs_service`, `decrypt_secret`, `encrypt_secret`).
- `app/services/vcs_service.py`: Removed `fetch_github_tree` (used only by `get_repo_tree`). Kept `fetch_github_file_content` because `app/api/routes/integrations.py:304` still calls it.
- `tests/test_remove_repo_file_routes.py`: Added route-registration and HTTP 404 guard tests.

---

## 2. Requirement Table

| Requirement | Status | Evidence (`CODE-READ` / `MEASURED`) |
|---|---|---|
| Show frontend calls neither route | Done | `git -C frontend grep -n "getRepoTree\|getFileContent\|/tree\|/files" lib/ app/ components/` -> 0 matches (`exit 1`) `[MEASURED]` |
| Remove `GET /repos/{repo_id}/tree` & `GET /repos/{repo_id}/files/{path}` | Done | `app/api/routes/repos.py` (-96 lines) `[MEASURED]` |
| Remove code used only by them (`fetch_github_tree`) | Done | `app/services/vcs_service.py` (-19 lines); `fetch_github_file_content` kept (`integrations.py:304`) `[CODE-READ]` |
| Leave `automation_service.py` cache invalidation alone | Done | `git diff main -- app/services/automation_service.py` empty `[MEASURED]` |
| Assert neither path in `app.routes` & both return 404 | Done | `tests/test_remove_repo_file_routes.py`: `2 passed, 4 warnings in 1.03s` `[MEASURED]` |
| Negative proof (routes restored -> fail -> removed -> pass) | Done | With routes present: `test_repo_tree_and_files_routes_not_registered` failed (`'/api/v1/repos/{repo_id}/tree'` in `app.routes`); `test_repo_tree_and_files_endpoints_return_404` failed (`403 == 404`). After removal: both pass `[MEASURED]` |

---

## 3. Full Test Suite (Before and After)

- **Before (`main`):** `8 failed, 71 passed, 5 warnings in 52.93s` `[MEASURED]`
- **After (`task-20-remove-repo-file-routes`):** `8 failed, 73 passed, 5 warnings in 35.55s` `[MEASURED]`
- **Pre-existing Failures (identical before and after, all `InsufficientPrivilegeError: new row violates row-level security policy for table "workspaces"`):**
  - `tests/test_evidence_suite.py`: `test_5_postmortem_api_lifecycle`, `test_6_analytics_dashboard_endpoint`, `test_7_events_list_endpoint`
  - `tests/test_repo_sync_dedup.py`: `test_repo_sync_deduplication_and_constraint`
  - `tests/test_task08_naive_utc.py`: `test_guard_b_all_sqlmodel_tables_flush_defaults`, `test_guard_c_real_routes_2xx_on_clean_db`, `test_guard_d_real_webhooks_end_to_end`, `test_base_table_refresh_merge_lifecycle`
- **New Tests:** `tests/test_remove_repo_file_routes.py::test_repo_tree_and_files_routes_not_registered` and `::test_repo_tree_and_files_endpoints_return_404` both pass.

---

## 4. Residue Check

- `tests/test_remove_repo_file_routes.py` performs zero database writes (in-process `ASGITransport` route check only). `[CODE-READ]`

---

## 5. Trap Checklist (A–L)

| ID | Trap | Status / Notes |
|---|---|---|
| A | Shared objects across tenants | Removed routes that leaked Redis-cached tree/file payloads across tenants before ownership check |
| B | Failure branches | N/A (routes removed; verified 404 on removed paths) |
| C | Compound conditions | N/A (no compound guards added) |
| D | Real code path | `tests/test_remove_repo_file_routes.py` hits `ASGITransport(app=app)` and inspects `app.routes` |
| E | Column types & deploy order | N/A (no schema changes) |
| F | Full suite | Full suite run before (`8 failed, 71 passed`) and after (`8 failed, 73 passed`) |
| G | Cleanup | No test data created by new tests |
| H | Name match | Exact FastAPI paths `/api/v1/repos/{repo_id}/tree` and `/api/v1/repos/{repo_id}/files/{path:path}` checked |
| I | Over-mocking | No mocks used in `test_remove_repo_file_routes.py` |
| J | Negative proof | Ran test with routes present (`2 failed`: route in `app.routes`, `403 != 404`), then removed routes (`2 passed`) |
| K | Unrequested changes | Only `repos.py`, `vcs_service.py` (`fetch_github_tree`), and `test_remove_repo_file_routes.py` changed |
| L | Local vs production | Local tests ran against Docker Postgres (`nexops_app_role`) and Redis (`127.0.0.1:6380`) |

---

## 6. Could NOT Verify

- No live GitHub API calls were made (not needed since the routes were removed).

---

## 7. Noticed But Not Touched

- `backend/app/api/routes/integrations.py:304` still calls `vcs_service.fetch_github_file_content(...)`.
- `backend/app/services/automation_service.py` cache invalidation for `cache:repo:tree:*` / `cache:repo:file:*` was left untouched per task scope.
