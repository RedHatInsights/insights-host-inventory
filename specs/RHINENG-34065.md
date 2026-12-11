# Spec: RHINENG-34065

## Summary
Fix PATCH /groups request renaming the RBAC workspace even when the request fails due to invalid host IDs.

## Root Cause
In `api/group.py`, the `patch_group_by_id` function calls `patch_rbac_workspace` (which renames the RBAC workspace via an external API call) before calling `patch_group` (which performs host ID validation and updates the database). If `patch_group` fails due to invalid host IDs, an `InventoryException` is raised and the request is aborted with HTTP 400, but the RBAC workspace has already been renamed.

## Plan

- `api/group.py` (modify): In `patch_group_by_id`, make three changes:

  1. **Save the original name before any modifications.** Before the `try` block, capture `original_name = group_to_update.name`. This is needed because `patch_group` calls `group.patch(patch_data)`, which mutates `group_to_update.name` in place. Without saving the original, the rename guard `new_name != group_to_update.name` would evaluate to `False` after `patch_group` runs, causing `patch_rbac_workspace` to be skipped entirely.

  2. **Validate host IDs before calling `patch_rbac_workspace`.** If `host_ids` are provided in the validated patch data, call `validate_add_host_list_to_group(host_ids, group_id, identity.org_id)` (imported from `lib.group_repository`) before the `patch_rbac_workspace` call. This ensures that invalid host IDs cause an `InventoryException` before the external RBAC rename happens. (`validate_add_host_list_to_group` will also be called again inside `patch_group` → `_add_hosts_to_group`, but the check is idempotent — it only queries the database — so the duplication is safe.)

  3. **Update the rename guard to use `original_name`.** Change the condition from `new_name and new_name != group_to_update.name and not inventory_config().bypass_kessel` to `new_name and new_name != original_name and not inventory_config().bypass_kessel`. This ensures the guard evaluates correctly regardless of when `patch_group` is called.

  The resulting order inside the `try` block should be:
  - Ungrouped check
  - Kessel access checks
  - Early host ID validation (new)
  - `patch_rbac_workspace` (guarded by `original_name`, kept before `patch_group`)
  - `patch_group`

- `tests/api/groups/test_groups_update.py` (modify): Add a new parametrized test (with `enable_kessel` fixture) that creates a group with a name, then attempts to PATCH it with both a new name and an invalid host ID. Parametrize the test with two cases:
  1. A malformed (non-UUID) host ID — this already fails schema validation (`InputGroupSchema` uses `verify_uuid_format`) and returns 400 before reaching the RBAC call, but it's included for completeness.
  2. A well-formed UUID that does not exist in the database — this is the critical regression case, since it passes schema validation and would only be caught by `validate_add_host_list_to_group` (or inside `patch_group`), which is the scenario the fix addresses.

  For both cases, assert that the response is 400 and that `patch_rbac_workspace` was never called, confirming that the RBAC workspace is not renamed when host validation fails. Model the test after `test_patch_group_RBAC_post_kessel_migration`, using `mocker.patch("api.group.patch_rbac_workspace")` and asserting its call count is 0.

## Constraints
- The `patch_rbac_workspace` call must remain *before* `patch_group` to avoid database-commit-then-RBAC-failure divergence (where the DB has the new name but RBAC still has the old one).
- The rename guard must compare against the saved `original_name`, not `group_to_update.name`, because `group.patch()` mutates the ORM object's `name` attribute in place.
- The early host-ID validation call is idempotent and safe to duplicate; it only queries the database without side effects.
