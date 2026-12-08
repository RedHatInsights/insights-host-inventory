# Spec: RHINENG-34065

## Summary
Fix PATCH /groups request renaming the RBAC workspace even when the request fails due to invalid host IDs.

## Root Cause
In `api/group.py`, the `patch_group_by_id` function calls `patch_rbac_workspace` (which renames the RBAC workspace via an external API call) before calling `patch_group` (which performs host ID validation and updates the database). If `patch_group` fails due to invalid host IDs, an `InventoryException` is raised and the request is aborted with HTTP 400, but the RBAC workspace has already been renamed.

## Plan

- `api/group.py` (modify): In `patch_group_by_id`, swap the order of `patch_group` and `patch_rbac_workspace` calls so that the database update and host validation (via `patch_group`) happens before the external RBAC workspace rename (via `patch_rbac_workspace`). The `patch_rbac_workspace` call (currently around line 422) should be moved to after the `patch_group` call (currently around line 425).

- `tests/api/groups/test_groups_update.py` (modify): Add a new test (with `enable_kessel` fixture) that creates a group with a name, then attempts to PATCH it with both a new name and an invalid host ID. Assert that the response is 400 and that `patch_rbac_workspace` was never called, confirming that the RBAC workspace is not renamed when the host validation fails. Model the test after `test_patch_group_RBAC_post_kessel_migration`, using `mocker.patch("api.group.patch_rbac_workspace")` and asserting its call count is 0.

## Constraints
- The reordering must preserve the existing condition guard on patch_rbac_workspace (new_name and new_name != group_to_update.name and not bypass_kessel) — only the position relative to patch_group changes.
