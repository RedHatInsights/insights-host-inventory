import pytest

from tests.helpers.api_utils import _INPUT_DATA
from tests.helpers.api_utils import STALENESS_WRITE_ALLOWED_RBAC_RESPONSE_FILES
from tests.helpers.api_utils import STALENESS_WRITE_PROHIBITED_RBAC_RESPONSE_FILES
from tests.helpers.api_utils import assert_response_status
from tests.helpers.api_utils import build_staleness_url
from tests.helpers.api_utils import run_rbac_test
from tests.helpers.staleness_test_constants import AT_EXACTLY_ONE_HOUR
from tests.helpers.staleness_test_constants import CUSTOM_STALENESS
from tests.helpers.staleness_test_constants import JUST_UNDER_ONE_HOUR
from tests.helpers.staleness_test_constants import assert_staleness_row_matches_triple
from tests.helpers.test_utils import USER_IDENTITY


@pytest.mark.parametrize(
    "input_data", (CUSTOM_STALENESS, {"conventional_time_to_stale": 100, "conventional_time_to_stale_warning": 200})
)
def test_create_staleness(api_create_staleness, api_get, db_get_staleness_culling, input_data):
    expected = {**_INPUT_DATA, **input_data}
    response_status, response_data = api_create_staleness(input_data)
    assert_response_status(response_status, 201)
    assert {field: response_data[field] for field in expected} == expected

    response_status, response_data = api_get(build_staleness_url())
    assert_response_status(response_status, 200)
    assert {field: response_data[field] for field in expected} == expected

    saved_org_id = response_data["org_id"]
    saved_data = db_get_staleness_culling(saved_org_id)

    assert saved_data is not None
    assert_staleness_row_matches_triple(saved_data, expected)


def test_create_staleness_at_defaults_does_not_persist_row(api_create_staleness, db_get_staleness_culling):
    """POST with default triple should not add a custom staleness row (RHINENG-20674)."""
    response_status, response_data = api_create_staleness(_INPUT_DATA)
    assert_response_status(response_status, 201)
    assert response_data["id"] == "system_default"
    org_id = response_data["org_id"]
    assert db_get_staleness_culling(org_id) is None


def test_create_staleness_just_under_one_hour_does_not_persist_row(api_create_staleness, db_get_staleness_culling):
    """POST with all fields +3599s (strictly under 1h) is default-equivalent: no custom row (matches PATCH)."""
    response_status, response_data = api_create_staleness(JUST_UNDER_ONE_HOUR)
    assert_response_status(response_status, 201)
    assert response_data["id"] == "system_default"
    assert db_get_staleness_culling(response_data["org_id"]) is None


def test_create_staleness_just_under_one_hour_replaces_custom_row(
    api_create_staleness, db_create_staleness_culling, db_get_staleness_culling
):
    """POST at +3599s when a custom row exists removes it (symmetric to PATCH, RHINENG-20674)."""
    db_create_staleness_culling(**CUSTOM_STALENESS)
    response_status, response_data = api_create_staleness(JUST_UNDER_ONE_HOUR)
    assert_response_status(response_status, 201)
    assert response_data["id"] == "system_default"
    assert db_get_staleness_culling(response_data["org_id"]) is None


def test_create_staleness_at_exactly_one_hour_creates_row(api_create_staleness, db_get_staleness_culling):
    """POST with each field offset by exactly +3600s is not default-equivalent; row is created."""
    response_status, response_data = api_create_staleness(AT_EXACTLY_ONE_HOUR)
    assert_response_status(response_status, 201)
    assert response_data["id"] != "system_default"
    row = db_get_staleness_culling(response_data["org_id"])
    assert row is not None
    assert_staleness_row_matches_triple(row, AT_EXACTLY_ONE_HOUR)


def test_create_staleness_at_defaults_replaces_custom_row(
    api_create_staleness, db_create_staleness_culling, db_get_staleness_culling
):
    """POST near-defaults when a custom row exists should delete the custom record (RHINENG-20674)."""
    db_create_staleness_culling(**CUSTOM_STALENESS)
    response_status, response_data = api_create_staleness(_INPUT_DATA)
    assert_response_status(response_status, 201)
    assert response_data["id"] == "system_default"
    assert db_get_staleness_culling(response_data["org_id"]) is None


@pytest.mark.parametrize("input_data", ({"conventional_time_to_stale": 1}, {"conventional_time_to_delete": 63072000}))
def test_create_staleness_with_only_one_data(api_create_staleness, api_get, db_get_staleness_culling, input_data):
    expected = {**_INPUT_DATA, **input_data}
    response_status, response_data = api_create_staleness(input_data)
    assert_response_status(response_status, 201)
    assert {field: response_data[field] for field in expected} == expected

    saved_org_id = response_data["org_id"]
    saved_data = db_get_staleness_culling(saved_org_id)

    assert_staleness_row_matches_triple(saved_data, expected)

    response_status, response_data = api_get(build_staleness_url())
    assert_response_status(response_status, 200)
    assert {field: response_data[field] for field in expected} == expected


def test_create_same_staleness(api_create_staleness):
    response_status, response_data = api_create_staleness(CUSTOM_STALENESS)
    assert_response_status(response_status, 201)

    response_status, response_data = api_create_staleness(CUSTOM_STALENESS)
    assert_response_status(response_status, 400)
    assert "already exists" in response_data["detail"]
    assert USER_IDENTITY["org_id"] in response_data["detail"]


def test_create_staleness_with_wrong_input(api_create_staleness):
    input_data = {
        "test_wrong_payload_data": "1",
    }
    response_status, response_data = api_create_staleness(input_data)
    assert_response_status(response_status, 400)


@pytest.mark.usefixtures("enable_rbac")
def test_create_staleness_rbac_allowed(subtests, mocker, api_create_staleness):
    run_rbac_test(
        subtests, mocker, api_create_staleness, STALENESS_WRITE_ALLOWED_RBAC_RESPONSE_FILES, 201, [_INPUT_DATA]
    )


@pytest.mark.usefixtures("enable_rbac")
def test_create_staleness_rbac_denied(subtests, mocker, api_create_staleness):
    run_rbac_test(
        subtests, mocker, api_create_staleness, STALENESS_WRITE_PROHIBITED_RBAC_RESPONSE_FILES, 403, [_INPUT_DATA]
    )


def test_create_improper_staleness(api_create_staleness, subtests):
    """Reject ordering inversions, including partial payloads merged with defaults."""
    fields = ("conventional_time_to_stale", "conventional_time_to_stale_warning", "conventional_time_to_delete")
    payloads = [
        {fields[0]: 604800, fields[1]: 1},
        {fields[2]: 1},
        dict(zip(fields, (1, 3, 2), strict=True)),
        dict(zip(fields, (2, 1, 3), strict=True)),
        dict(zip(fields, (2, 3, 1), strict=True)),
    ]
    for input_data in payloads:
        with subtests.test(input_data=input_data):
            response_status, response_data = api_create_staleness(input_data)
            assert_response_status(response_status, 400)
            assert "must be lower than" in response_data["detail"]
            assert "conventional_time_to_" in response_data["detail"]


def test_create_staleness_invalid_values(api_create_staleness, subtests):
    limits = {
        "conventional_time_to_stale": 604800,
        "conventional_time_to_stale_warning": 15552000,
        "conventional_time_to_delete": 63072000,
    }
    for field, maximum in limits.items():
        for value in (0, "abc", -1, 3.5, [], {}, maximum + 1):
            with subtests.test(field=field, value=value):
                response_status, response_data = api_create_staleness({field: value})
                assert_response_status(response_status, 400)
                detail = response_data["detail"]
                assert field in detail
                if not isinstance(value, int):
                    assert "integer" in detail
                elif value <= 0:
                    assert "minimum" in detail
                else:
                    assert str(maximum) in detail


def test_create_staleness_with_unknown_field(api_create_staleness, api_get):
    """Unknown input is rejected, and raw GET must not expose it (IQE only checks omission)."""
    response_status, response_data = api_create_staleness({"conventional_time_to_stale": 86400, "bad_field": 86400})
    assert_response_status(response_status, 400)
    assert "bad_field" in response_data["detail"]
    assert "unknown" in response_data["detail"].lower()

    response_status, response_data = api_get(build_staleness_url())
    assert_response_status(response_status, 200)
    assert "bad_field" not in response_data
    assert {field: response_data[field] for field in _INPUT_DATA} == _INPUT_DATA


@pytest.mark.parametrize(
    "immutables",
    (
        {
            "immutable_time_to_stale": 172800,
            "immutable_time_to_stale_warning": 1,
            "immutable_time_to_delete": 63072000,
        },
        {
            "immutable_time_to_stale": 172800,
            "immutable_time_to_stale_warning": 15552000,
            "immutable_time_to_delete": 1,
        },
        {
            "immutable_time_to_stale": 172800,
            "immutable_time_to_stale_warning": 64000000,
            "immutable_time_to_delete": 63072000,
        },
    ),
)
def test_create_staleness_ignores_immutable_fields(api_create_staleness, db_get_staleness_culling, immutables):
    """Test that immutable staleness fields are ignored even when they have invalid values."""
    input_data = {**CUSTOM_STALENESS, **immutables}
    response_status, response_data = api_create_staleness(input_data)
    # Should succeed even with invalid immutable field values, as they are filtered out
    assert_response_status(response_status, 201)

    saved_org_id = response_data["org_id"]
    saved_data = db_get_staleness_culling(saved_org_id)

    # Verify only conventional fields were saved, immutable fields were ignored
    assert_staleness_row_matches_triple(saved_data, CUSTOM_STALENESS)


def test_create_staleness_invalidates_cache(mocker, api_create_staleness):
    invalidate_mock = mocker.patch("api.staleness.invalidate_org_staleness_caches")
    response_status, response_data = api_create_staleness(CUSTOM_STALENESS)
    assert_response_status(response_status, 201)
    invalidate_mock.assert_called_once_with(response_data["org_id"])


def test_create_staleness_at_defaults_replaces_custom_row_invalidates_cache(
    mocker, api_create_staleness, db_create_staleness_culling
):
    saved_staleness = db_create_staleness_culling(**CUSTOM_STALENESS)
    invalidate_mock = mocker.patch("api.staleness.invalidate_org_staleness_caches")
    response_status, response_data = api_create_staleness(_INPUT_DATA)
    assert_response_status(response_status, 201)
    invalidate_mock.assert_called_once_with(saved_staleness.org_id)


def test_create_staleness_error_does_not_invalidate_cache(mocker, api_create_staleness):
    invalidate_mock = mocker.patch("api.staleness.invalidate_org_staleness_caches")
    response_status, _ = api_create_staleness({"invalid_field": "val"})
    assert_response_status(response_status, 400)
    invalidate_mock.assert_not_called()


def test_create_duplicate_staleness_does_not_invalidate_cache(
    mocker, api_create_staleness, db_create_staleness_culling
):
    db_create_staleness_culling(**CUSTOM_STALENESS)
    invalidate_mock = mocker.patch("api.staleness.invalidate_org_staleness_caches")

    response_status, _ = api_create_staleness(CUSTOM_STALENESS)
    assert_response_status(response_status, 400)
    invalidate_mock.assert_not_called()


def test_create_staleness_at_defaults_without_custom_row_does_not_invalidate_cache(mocker, api_create_staleness):
    invalidate_mock = mocker.patch("api.staleness.invalidate_org_staleness_caches")
    response_status, response_data = api_create_staleness(_INPUT_DATA)
    assert_response_status(response_status, 201)
    assert response_data["id"] == "system_default"
    invalidate_mock.assert_not_called()
