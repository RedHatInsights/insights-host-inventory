# Spec: RHINENG-11474

## Summary
Create automated QE tests for the POST /hosts/checkin endpoint in the IQE host inventory plugin.

## Root Cause
The POST /hosts/checkin endpoint lacks comprehensive automated QE tests in the IQE test suite. While some basic tests exist, they do not cover all edge cases and error scenarios (such as invalid checkin frequency, missing canonical facts, and non-existent hosts) that are handled by the API.

## Plan

- `iqe-host-inventory-plugin/iqe_host_inventory/tests/rest/test_host_checkin.py` (modify): Add comprehensive tests for the POST /hosts/checkin endpoint covering error and edge-case scenarios. The file already has a happy-path test and a helper `assert_checkin_response`. Add the following new test functions, following the same style (typed signatures, docstrings with metadata blocks, `pytest.mark.ephemeral`):

1. A test for valid `checkin_frequency` — create a host via Kafka, call `host_checkin_response` with `checkin_frequency=60`, assert 201 and use the existing `assert_checkin_response` helper.

2. A parametrized test for invalid `checkin_frequency` values (`-1`, `0`, `2881`, `"not a number"`) — create a host, call `host_checkin_response` with each bad value, assert 400. The wrapper's type hint is `int | None` but Python won't enforce it at runtime so string values can be passed through.

3. A parametrized test for missing canonical facts — use the `_base_wrapper` accessor on the hosts API to POST to `/hosts/checkin` with bodies `{}` and `{"checkin_frequency": 720}`, assert 400. Direct wrapper usage is needed because `host_checkin_response` filters out `None` kwargs, and we need to send a truly empty body.

4. A test for a non-existent host — call `host_checkin_response` with `insights_id` set to a freshly generated UUID (import `generate_uuid` from `iqe_host_inventory.utils.datagen_utils`), assert 404.

5. A test that `branch_id` is ignored — create a host, use the `_base_wrapper` to POST to `/hosts/checkin?branch_id=<uuid>` with the host's insights_id, assert 201 and correct host ID in the response.

## Constraints
- Do not modify any application source code — only the IQE test file.
- Invalid checkin_frequency values must include boundary cases: -1, 0, 2881 (outside the 1-2880 range), and a non-numeric string.
- The no-canonical-facts test must send a truly empty JSON body, not rely on the host_checkin_response wrapper which filters None values.
