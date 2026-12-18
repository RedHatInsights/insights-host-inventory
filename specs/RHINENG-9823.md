# Spec: RHINENG-9823

## Summary
Support specifying individual filters (display_name, status, operating system, data collector/reporter, rhc status, system update method, last seen, group, tags) directly in the Host Inventory Export request's filters object.

## Root Cause
The Host Inventory Export service currently only extracts 'view_id' and 'configuration' from the export request's 'filters' field. It does not extract or process the individual filters (such as display_name, status, operating_system, etc.) that can be specified directly in the export request's 'filters' object. Furthermore, the ExportFilters schema in app/queue/export_service_mq.py does not declare these fields, meaning they are not validated or mapped to the host query filters.

## Plan

- `app/queue/export_service.py` (modify): Four changes in this file:

1. Update `extract_export_svc_data` to also return a `direct_filters` dict containing the remaining export filter keys after removing `view_id` and `configuration`. Update the return type annotation to an 8-tuple.

2. Add a new helper function `_direct_filters_to_query_filters(direct_filters)` that translates user-facing direct filter keys into the internal structures expected by `_config_filters_to_query_filters` / `_build_filter`. The translation must:
   - Map `display_name` → `hostname_or_id` (placed under the `"host"` namespace).
   - Map `status` → `staleness` (placed under the `"host"` namespace).
   - Map `data_collector` → `registered_with` (placed under the `"host"` namespace).
   - Map `group` → `workspace_name` or `workspace_id` as appropriate (placed under the `"host"` namespace).
   - Map `last_seen` → `last_check_in_start` / `last_check_in_end` (placed under the `"host"` namespace).
   - Place keys already present in `VALID_HOST_FILTER_KEYS` (e.g. `staleness`, `tags`) directly into the `"host"` namespace.
   - Wrap system-profile filters (`operating_system`, `rhc_status`, `system_update_method`) under a `"system_profile"` key in the query-filter dict so `_build_filter` receives them in the expected namespace.
   - After building the `{"host": …, "system_profile": …}` dict, delegate to `_config_filters_to_query_filters` to produce the `(host_filter, query_filter)` tuple (reusing the existing `workspace_name→group_name` and `workspace_id→group_ids` mappings).

3. Add a new helper `_validate_direct_filters(direct_filters)` that runs the same date and range validation as `_validate_host_filters` (from `api.views_validation`) on the host-level keys extracted from `direct_filters`. This ensures that malformed date values (e.g. `last_check_in_start: "not-a-date"`) are caught before they reach `_last_check_in_filter` (which calls `parser.isoparse` and raises `ValueError` — an exception `create_export` does not catch). Validation failures must be reported through the export error response (call `_fail` with HTTP 400).

4. Update `create_export`: unpack the new 8th tuple element (`direct_filters`) from `extract_export_svc_data`, and add an `elif direct_filters:` branch after the `configuration` branch. In this new branch:
   - Call `_validate_direct_filters(direct_filters)` and on `ValidationException` call `_fail(…, 400)` and return.
   - Call `_direct_filters_to_query_filters(direct_filters)` to populate `host_filter` and `query_filter`.
   - Run the same app-entitlement checks that the `view_id` and `configuration` branches perform: call `get_allowed_app_services`, reject unauthorized app-data query filters, and call `_check_dedicated_host_filter_permissions` on `host_filter`. Without this gate a caller lacking an app entitlement could submit app-specific host filters (e.g. `recommendation_severity`) and infer which hosts match from the exported rows.
   - Log that direct export filters are being applied.

- `tests/export/test_view_export.py` (modify): Add a new test class (e.g. `TestCreateExportWithDirectFilters`) with tests that verify direct filters are correctly applied. Tests should follow the existing patterns in `TestCreateExportWithInlineConfiguration`, using the `_create_export` and `_capture_posted_body` helpers. Include at minimum: (1) a test that a `display_name` filter restricts exported hosts to matching names, (2) a test that a `staleness` filter restricts exported hosts, (3) a test that `tags` filter works, (4) a test that direct filters in the `filters` dict are ignored when `view_id` is also present, (5) a test that direct filters are ignored when `configuration` is also present, (6) a test that an `operating_system` direct filter is correctly namespaced under `system_profile` and applied to host retrieval, (7) a test that a malformed date value (e.g. `last_check_in_start: "not-a-date"`) returns an export error response with HTTP 400 instead of stranding the export, and (8) a test that an app-specific host filter (e.g. `recommendation_severity`) is rejected with HTTP 403 when the caller lacks the corresponding app entitlement.

## Constraints
- Must maintain backward compatibility: existing view_id and configuration paths must behave identically
- ExportFilters marshmallow schema (export_service_mq.py) must NOT be changed — it uses unknown=INCLUDE intentionally to support other applications' messages
- Direct filters accept user-facing key names (e.g. `display_name`, `status`, `operating_system`) and the helper must translate them to the internal key names and namespace structure expected by `_config_filters_to_query_filters` and `_build_filter`
- Direct filter date values must be validated before reaching `_last_check_in_filter` / `_updated_filter`; `parser.isoparse` `ValueError` is not caught by `create_export`'s `except InventoryException` handler
- App-entitlement checks must apply to direct filters the same way they apply to view_id and configuration branches
