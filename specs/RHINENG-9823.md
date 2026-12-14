# Spec: RHINENG-9823

## Summary
Support specifying individual filters (display_name, status, operating system, data collector/reporter, rhc status, system update method, last seen, group, tags) directly in the Host Inventory Export request's filters object.

## Root Cause
The Host Inventory Export service currently only extracts 'view_id' and 'configuration' from the export request's 'filters' field. It does not extract or process the individual filters (such as display_name, status, operating_system, etc.) that can be specified directly in the export request's 'filters' object. Furthermore, the ExportFilters schema in app/queue/export_service_mq.py does not declare these fields, meaning they are not validated or mapped to the host query filters.

## Plan

- `app/queue/export_service.py` (modify): Three changes in this file:

1. Update `extract_export_svc_data` to also return a `direct_filters` dict containing the remaining export filter keys after removing `view_id` and `configuration`. Update the return type annotation to an 8-tuple.

2. Add a new helper function `_direct_filters_to_query_filters(direct_filters)` that separates keys present in `VALID_HOST_FILTER_KEYS` (imported from `api.views_validation`) into the "host" sub-dict and leaves everything else at the top level, then delegates to the existing `_config_filters_to_query_filters` to produce the `(host_filter, query_filter)` tuple. This reuses the existing workspace_name→group_name and workspace_id→group_ids mappings.

3. Update `create_export`: unpack the new 8th tuple element (`direct_filters`) from `extract_export_svc_data`, and add an `elif direct_filters:` branch after the `configuration` branch. In this new branch, call `_direct_filters_to_query_filters(direct_filters)` to populate `host_filter` and `query_filter`. Log that direct export filters are being applied.

- `tests/export/test_view_export.py` (modify): Add a new test class (e.g. `TestCreateExportWithDirectFilters`) with tests that verify direct filters are correctly applied. Tests should follow the existing patterns in `TestCreateExportWithInlineConfiguration`, using the `_create_export` and `_capture_posted_body` helpers. Include at minimum: (1) a test that a `display_name` filter restricts exported hosts to matching names, (2) a test that a `staleness` filter restricts exported hosts, (3) a test that `tags` filter works, (4) a test that direct filters in the `filters` dict are ignored when `view_id` is also present, and (5) a test that direct filters are ignored when `configuration` is also present.

## Constraints
- Must maintain backward compatibility: existing view_id and configuration paths must behave identically
- ExportFilters marshmallow schema (export_service_mq.py) must NOT be changed — it uses unknown=INCLUDE intentionally to support other applications' messages
- Direct filters must use the same key names and value formats as the HostFiltersSchema and view configuration filters
