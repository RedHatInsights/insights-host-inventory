# Spec: RHINENG-2219

## Summary
Notifications do not honor Inventory Group permissions due to missing recipients_authorization_criterion in HBI notification payloads

## Root Cause
Notifications sent by HBI (such as system-deleted, system-became-stale, and new-system-registered) do not include the `recipients_authorization_criterion` field in their payloads. Consequently, the Notifications service cannot filter notification recipients based on per-resource permissions (e.g., Inventory Group permissions or Kessel workspaces), leading to notifications leaking to unauthorized users.

## Plan

- `app/queue/notifications.py` (modify): Add a `recipients_authorization_criterion` field (using `fields.Dict()`) to `BaseNotificationSchema`. In `build_base_notification_obj`, populate `complete_base_obj` (the non-validation-error branch) with a `recipients_authorization_criterion` dict containing the host's type (name: host, namespace: hbi), its id as a string, and relation: view.

- `tests/helpers/mq_utils.py` (modify): In `assert_delete_notification_is_valid`, add `recipients_authorization_criterion` to `expected_keys` and assert its value matches the expected structure using the host's id. In `assert_stale_notification_is_valid`, add `recipients_authorization_criterion` to `expected_root_keys` and assert its value matches the expected structure using the host's id. In `assert_system_registered_notification_is_valid`, add `recipients_authorization_criterion` to `expected_keys` and assert its value.

- `tests/mq/test_notifications.py` (modify): In `_assert_notification_envelope`, make the expected root-level key set conditional on `event_type`: for non-validation-error types, include `recipients_authorization_criterion` in the expected set. In `_assert_host_notification`, assert that `recipients_authorization_criterion` has the correct structure and that its `id` matches `host["id"]`. Validation-error contract tests should continue to assert the field is absent.

## Constraints
- recipients_authorization_criterion must NOT be included in validation-error notifications (those lack a host ID)
- The host id in recipients_authorization_criterion must be serialized as a plain string UUID (not a urn or object)
