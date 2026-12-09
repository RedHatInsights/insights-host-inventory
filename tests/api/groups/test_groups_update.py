import contextlib
import json
from copy import deepcopy
from datetime import UTC
from datetime import datetime
from unittest import mock

import pytest
from dateutil import parser

from app.auth.identity import Identity
from app.auth.identity import to_auth_header
from app.models.schemas.mq import GROUP_NAME_VALIDATION_ERROR
from app.serialization import serialize_rbac_workspace_with_host_count
from lib.host_repository import get_host_counts_batch
from tests.helpers.api_utils import GROUP_URL
from tests.helpers.api_utils import INVALID_GROUP_NAMES
from tests.helpers.api_utils import assert_group_response
from tests.helpers.api_utils import assert_response_status
from tests.helpers.api_utils import create_mock_rbac_response
from tests.helpers.api_utils import mocked_patch_workspace_name_exists
from tests.helpers.test_utils import SYSTEM_IDENTITY
from tests.helpers.test_utils import USER_IDENTITY
from tests.helpers.test_utils import generate_uuid


@pytest.mark.parametrize(
    "num_hosts",
    [0, 3, 5],
)
@pytest.mark.parametrize("patch_name", [True, False])
def test_patch_group_happy_path(
    db_create_group,
    db_create_host,
    db_get_group_by_id,
    db_get_hosts_for_group,
    api_patch_group,
    num_hosts,
    patch_name,
    event_producer,
    mocker,
):
    # Create a group with no hosts
    mocker.patch.object(event_producer, "write_event")
    before_create = datetime.now(UTC)
    group = db_create_group("test_group")
    after_create = datetime.now(UTC)
    group_id = group.id
    original_created = group.created_on
    orig_modified_on = group.modified_on
    assert len(db_get_hosts_for_group(group_id)) == 0

    host_id_list = [str(db_create_host().id)]

    patch_doc = {"host_ids": host_id_list}
    if patch_name:
        patch_doc["name"] = "modified_group"

    response_status, response_data = api_patch_group(group_id, patch_doc)
    assert_response_status(response_status, 200)
    retrieved_group = db_get_group_by_id(group_id)

    if patch_name:
        assert retrieved_group.name == "modified_group"
    else:
        assert retrieved_group.name == "test_group"

    assert str(db_get_hosts_for_group(group_id)[0].id) == host_id_list[0]
    assert event_producer.write_event.call_count == 1

    # Patch again with different hosts and re-validate
    event_producer.write_event.reset_mock()
    host_id_list = [str(db_create_host().id) for _ in range(num_hosts)]

    patch_doc = {"host_ids": host_id_list}
    if patch_name:
        patch_doc["name"] = "modified_again"

    response_status, response_data = api_patch_group(group_id, patch_doc)
    assert_response_status(response_status, 200)
    assert_group_response(response_data, db_get_group_by_id(group_id), num_hosts)
    assert parser.isoparse(response_data["created"]) == original_created
    assert before_create <= original_created <= after_create
    assert before_create <= parser.isoparse(response_data["updated"]) <= datetime.now(UTC)
    retrieved_group = db_get_group_by_id(group_id)

    if patch_name:
        assert retrieved_group.name == "modified_again"
    else:
        assert retrieved_group.name == "test_group"

    for host in db_get_hosts_for_group(group_id):
        assert str(host.id) in host_id_list

    assert_response_status(response_status, 200)
    # Assert that the modified_on date has been updated
    assert retrieved_group.modified_on > orig_modified_on

    # Confirm that the updated date on the json data matches the date in the DB
    assert parser.isoparse(response_data["updated"]) == retrieved_group.modified_on

    # Validate the event_producer's messages
    # Call count should be the num_hosts +1 since the first message is the existing host being removed
    assert event_producer.write_event.call_count == num_hosts + 1
    for call_arg in event_producer.write_event.call_args_list[1:]:
        event = json.loads(call_arg[0][0])
        host = event["host"]
        assert host["id"] in host_id_list
        assert host["groups"][0]["id"] == str(group_id)
        assert "host_count" not in host["groups"][0]
        assert event["platform_metadata"] == {"b64_identity": to_auth_header(Identity(obj=USER_IDENTITY))}


def test_patch_group_wrong_org_id_for_group(
    db_create_group_with_hosts, db_create_host, db_get_hosts_for_group, api_patch_group
):
    # Create a group with 2 hosts
    group = db_create_group_with_hosts("test_group", 2)
    assert len(db_get_hosts_for_group(group.id)) == 2

    # Make an identity with a different org_id and account
    diff_identity = deepcopy(SYSTEM_IDENTITY)
    diff_identity["org_id"] = "diff_id"
    diff_identity["account"] = "diff_id"

    host_id_list = [str(db_create_host().id) for _ in range(5)]

    patch_doc = {"name": "modified_group", "host_ids": host_id_list}

    response_status, response_data = api_patch_group(group.id, patch_doc, diff_identity)

    # It can't find a group with that ID within the user's org, so it should return 404
    assert_response_status(response_status, 404)


def test_patch_group_existing_name_different_org(
    db_create_group_with_hosts, db_create_host, db_get_hosts_for_group, api_patch_group
):
    # Create a group with 2 hosts
    group = db_create_group_with_hosts("test_group", 2)
    assert len(db_get_hosts_for_group(group.id)) == 2

    # Make an identity with a different org_id and account
    diff_identity = deepcopy(SYSTEM_IDENTITY)
    diff_identity["org_id"] = "diff_id"
    diff_identity["account"] = "diff_id"

    host_id_list = [str(db_create_host().id) for _ in range(5)]

    patch_doc = {"name": "modified_group", "host_ids": host_id_list}

    response_status, response_data = api_patch_group(group.id, patch_doc, diff_identity)

    # It can't find a group with that ID within the user's org, so it should return 404
    assert_response_status(response_status, 404)


def test_patch_group_hosts_from_different_group(
    db_create_group_with_hosts, api_patch_group, db_get_hosts_for_group, event_producer, mocker
):
    """Patching a group's host_ids to include a host from another group should move that host."""
    mocker.patch.object(event_producer, "write_event")
    # Create 2 groups: existing_group has 3 hosts, new_group has 1 host
    group_id = db_create_group_with_hosts("existing_group", 3).id
    host_to_move_id = str(db_get_hosts_for_group(group_id)[0].id)
    new_id = db_create_group_with_hosts("new_group", 1).id

    patch_doc = {"host_ids": [host_to_move_id]}

    response_status, _ = api_patch_group(new_id, patch_doc)

    # Moving a host between groups is now allowed; expect 200.
    assert_response_status(response_status, 200)

    # Host should now be in new_group only; existing_group should have the other 2
    new_group_host_ids = [str(h.id) for h in db_get_hosts_for_group(new_id)]
    existing_group_host_ids = [str(h.id) for h in db_get_hosts_for_group(group_id)]
    assert new_group_host_ids == [host_to_move_id]
    assert host_to_move_id not in existing_group_host_ids
    assert len(existing_group_host_ids) == 2

    # Events for the host moved into new_group and for the host removed from new_group (to ungrouped)
    assert event_producer.write_event.call_count == 2


@pytest.mark.usefixtures("enable_rbac", "event_producer")
def test_patch_groups_RBAC_allowed_specific_groups(mocker, db_create_group_with_hosts, api_patch_group):
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")
    mocker.patch("api.group.patch_rbac_workspace")
    group_id = str(db_create_group_with_hosts("new_group", 3).id)
    # Make a list of allowed group IDs (including some mock ones)
    group_id_list = [generate_uuid(), group_id, generate_uuid()]

    # Grant permissions to all 3 groups
    mock_rbac_response = create_mock_rbac_response(
        "tests/helpers/rbac-mock-data/inv-groups-write-resource-defs-template.json"
    )
    mock_rbac_response[0]["resourceDefinitions"][0]["attributeFilter"]["value"] = group_id_list

    get_rbac_permissions_mock.return_value = mock_rbac_response
    patch_doc = {"name": "new_name"}

    response_status, _ = api_patch_group(group_id, patch_doc)

    # Should be allowed
    assert_response_status(response_status, 200)


@pytest.mark.usefixtures("enable_rbac")
def test_patch_groups_RBAC_denied_specific_groups(mocker, db_create_group_with_hosts, api_patch_group, audit_output):
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")
    group_id = str(db_create_group_with_hosts("new_group", 3).id)

    # Deny access to created group
    mock_rbac_response = create_mock_rbac_response(
        "tests/helpers/rbac-mock-data/inv-groups-write-resource-defs-template.json"
    )
    mock_rbac_response[0]["resourceDefinitions"][0]["attributeFilter"]["value"] = [generate_uuid(), generate_uuid()]
    get_rbac_permissions_mock.return_value = mock_rbac_response

    patch_doc = {"name": "new_name"}
    response_status, _ = api_patch_group(group_id, patch_doc)

    # Access was not granted
    assert_response_status(response_status, 403)
    (event,) = map(json.loads, audit_output.getvalue().splitlines())
    assert (event["resource_type"], event["resource_id"]) == ("workspace", group_id)


def test_patch_group_no_name(
    db_create_group_with_hosts,
    api_patch_group,
    db_get_group_by_id,
    db_get_hosts_for_group,
    event_producer,
    mocker,
    subtests,
):
    mocker.patch.object(event_producer, "write_event")
    group = db_create_group_with_hosts("test_group", 2)
    original_host_ids = {host.id for host in db_get_hosts_for_group(group.id)}
    for name in ("", "a" * 256):
        with subtests.test(name=name):
            response_status, body = api_patch_group(group.id, {"name": name})
            assert_response_status(response_status, 400)
            assert "name" in body["detail"]
            assert "between 1 and 255" in body["detail"]
            assert db_get_group_by_id(group.id).name == "test_group"
            assert {host.id for host in db_get_hosts_for_group(group.id)} == original_host_ids
            event_producer.write_event.assert_not_called()


@pytest.mark.parametrize("new_name", INVALID_GROUP_NAMES[:5])
def test_patch_group_invalid_characters(
    db_create_group_with_hosts, api_patch_group, db_get_group_by_id, event_producer, mocker, new_name
):
    mocker.patch.object(event_producer, "write_event")
    group = db_create_group_with_hosts("test_group", 2)
    patch_doc = {"name": new_name}

    response_status, response_data = api_patch_group(group.id, patch_doc)

    assert_response_status(response_status, 400)
    assert GROUP_NAME_VALIDATION_ERROR in str(response_data["detail"])
    assert db_get_group_by_id(group.id).name == "test_group"
    assert event_producer.write_event.call_count == 0


@pytest.mark.parametrize("host_in_other_org", [True, False])
def test_patch_group_hosts_in_diff_org(
    db_create_group_with_hosts,
    api_patch_group,
    db_create_host,
    db_get_hosts_for_group,
    db_get_group_by_id,
    host_in_other_org,
    event_producer,
    mocker,
):
    mocker.patch.object(event_producer, "write_event")

    # Create a group
    group = db_create_group_with_hosts("test_group", 2)
    orig_modified_on = group.modified_on
    group_id = group.id
    original_host_ids = {host.id for host in db_get_hosts_for_group(group_id)}

    # Make an identity with a different org_id and account
    diff_identity = deepcopy(SYSTEM_IDENTITY)
    diff_identity["org_id"] = "diff_id"
    diff_identity["account"] = "diff_id"

    # Create 3 hosts in the same org
    host_id_list = [str(db_create_host().id) for _ in range(3)]

    if host_in_other_org:  # noqa: SIM108
        # Create one host in a different org
        invalid_host_id = db_create_host(identity=diff_identity).id
    else:
        # Append a UUID not associated with any host
        invalid_host_id = generate_uuid()

    host_id_list.append(str(invalid_host_id))
    patch_doc = {"name": "must_not_be_applied", "host_ids": host_id_list}

    response_status, response_data = api_patch_group(group_id, patch_doc)

    # It can't find that host in the current org
    assert_response_status(response_status, 400)
    assert str(invalid_host_id) in response_data["detail"]

    # There should still only be 2 hosts on the group
    assert {host.id for host in db_get_hosts_for_group(group_id)} == original_host_ids
    assert db_get_group_by_id(group_id).name == "test_group"

    # The group
    assert db_get_group_by_id(group_id).modified_on == orig_modified_on

    # Make sure no events got produced
    assert event_producer.write_event.call_count == 0


def test_patch_group_name_only(
    db_create_group_with_hosts, db_get_group_by_id, db_get_hosts_for_group, api_patch_group, event_producer, mocker
):
    # Create a group with one host
    mocker.patch.object(event_producer, "write_event")
    before_create = datetime.now(UTC)
    group = db_create_group_with_hosts("test_group", 1)
    after_create = datetime.now(UTC)
    group_id = group.id
    original_created = group.created_on
    orig_modified_on = group.modified_on

    host_id = str(db_get_hosts_for_group(group_id)[0].id)
    patch_doc = {"name": "modified_group"}

    response_status, response_data = api_patch_group(group_id, patch_doc)
    assert_response_status(response_status, 200)
    retrieved_group = db_get_group_by_id(group_id)
    assert_group_response(response_data, retrieved_group, 1)
    assert response_data["org_id"] == USER_IDENTITY["org_id"]
    assert response_data["account"] == USER_IDENTITY["account_number"]
    assert parser.isoparse(response_data["created"]) == original_created
    assert before_create <= original_created <= after_create
    assert before_create <= parser.isoparse(response_data["updated"]) <= datetime.now(UTC)

    assert retrieved_group.name == "modified_group"
    assert str(db_get_hosts_for_group(group_id)[0].id) == host_id
    assert retrieved_group.modified_on > orig_modified_on

    # Confirm that the updated date on the json data matches the date in the DB
    assert parser.isoparse(response_data["updated"]) == retrieved_group.modified_on

    # Validate the event_producer's message
    assert event_producer.write_event.call_count == 1
    host = json.loads(event_producer.write_event.call_args_list[0][0][0])["host"]
    assert host["id"] == host_id
    assert host["groups"][0]["id"] == str(group_id)
    assert host["groups"][0]["name"] == "modified_group"


def test_patch_group_same_hosts(
    db_create_group_with_hosts, db_get_hosts_for_group, api_patch_group, event_producer, mocker
):
    # Create a group with hosts
    mocker.patch.object(event_producer, "write_event")
    group = db_create_group_with_hosts("test_group", 5)
    group_id = group.id
    host_id_list = [str(host.id) for host in db_get_hosts_for_group(group_id)]

    patch_doc = {"name": "modified_group", "host_ids": host_id_list}
    response_status, _ = api_patch_group(group_id, patch_doc)
    assert_response_status(response_status, 200)

    # Validate that we only sent 1 message per host
    assert event_producer.write_event.call_count == 5
    for call_arg in event_producer.write_event.call_args_list:
        host = json.loads(call_arg[0][0])["host"]
        assert host["id"] in host_id_list
        assert host["groups"][0]["id"] == str(group_id)


def test_patch_group_duplicate_host_ids(
    db_create_group, db_create_host, db_get_group_by_id, api_patch_group, event_producer, mocker
):
    # Create a group with hosts
    mocker.patch.object(event_producer, "write_event")
    group = db_create_group("test_group")
    group_id = group.id
    host_id = str(db_create_host().id)

    patch_doc = {"name": "modified_group", "host_ids": [host_id, host_id]}
    response_status, response_data = api_patch_group(group_id, patch_doc)
    assert_response_status(response_status, 400)
    assert "Host IDs must be unique." in response_data["detail"]
    assert db_get_group_by_id(group_id).name == "test_group"
    event_producer.write_event.assert_not_called()


def test_patch_group_both_add_and_remove_hosts(
    db_create_group_with_hosts,
    db_get_hosts_for_group,
    db_create_host,
    db_get_ungrouped_group,
    api_patch_group,
    event_producer,
    mocker,
):
    # Create a group with hosts
    mocker.patch.object(event_producer, "write_event")
    group = db_create_group_with_hosts("test_group", 3)
    group_id = group.id
    original_host_id_list = [str(host.id) for host in db_get_hosts_for_group(group_id)]

    # Two hosts dropped, one host persists, two hosts added
    new_host_id_list = [original_host_id_list[0], str(db_create_host().id), str(db_create_host().id)]

    patch_doc = {"name": "modified_group", "host_ids": new_host_id_list}
    response_status, _ = api_patch_group(group_id, patch_doc)
    assert_response_status(response_status, 200)

    # We should have sent 5 messages:
    # 2 for the removed hosts, 1 for the persisting host, 2 for new hosts
    assert event_producer.write_event.call_count == 5
    for call_arg in event_producer.write_event.call_args_list:
        host = json.loads(call_arg[0][0])["host"]
        if host["id"] in new_host_id_list:
            assert host["id"] in new_host_id_list
            assert host["groups"][0]["id"] == str(group_id)
        else:
            assert host["groups"][0]["id"] == str(db_get_ungrouped_group(USER_IDENTITY["org_id"]).id)
            assert host["groups"][0]["ungrouped"] is True


@pytest.mark.usefixtures("enable_kessel")
@pytest.mark.parametrize("update_name", [True, False])
def test_patch_group_RBAC_post_kessel_migration(
    update_name,
    mocker,
    api_patch_group,
    db_create_group_with_hosts,
    db_create_group,
    db_create_host,
    event_producer,
    db_get_hosts_for_group,
):
    mocker.patch.object(event_producer, "write_event")
    patch_rbac_workspace_mock = mocker.patch("api.group.patch_rbac_workspace")

    group = db_create_group_with_hosts("old_name", 2)
    group_id = str(group.id)
    original_host_id_list = [str(host.id) for host in db_get_hosts_for_group(group_id)]
    new_host_id_list = [str(db_create_host().id)]
    ungrouped_group_id = str(db_create_group("ungrouped_group", ungrouped=True).id)

    new_group_data = {"host_ids": new_host_id_list}
    if update_name:
        new_group_data["name"] = "new_name"

    response_status, _ = api_patch_group(group_id, new_group_data)

    # If group name was updated, it should have made a request to RBAC
    if update_name:
        assert patch_rbac_workspace_mock.call_args_list[0][0][0] == group_id
        assert patch_rbac_workspace_mock.call_args_list[0][1]["name"] == "new_name"
    else:
        assert len(patch_rbac_workspace_mock.call_args_list) == 0

    assert_response_status(response_status, 200)
    # 1 for each host (2 originals + 1 new)
    assert event_producer.write_event.call_count == 3

    # Check that the removed hosts were assigned to the ungrouped group
    for host in db_get_hosts_for_group(ungrouped_group_id):
        assert str(host.id) in original_host_id_list
        assert host.groups[0]["id"] == ungrouped_group_id

    assert str(db_get_hosts_for_group(group_id)[0].id) == new_host_id_list[0]


@pytest.mark.usefixtures("enable_rbac")
def test_patch_ungrouped_name_is_denied(db_create_group, db_get_group_by_id, api_patch_group, event_producer, mocker):
    mocker.patch.object(event_producer, "write_event")
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")
    mock_rbac_response = create_mock_rbac_response(
        "tests/helpers/rbac-mock-data/inv-groups-write-resource-defs-template.json"
    )
    get_rbac_permissions_mock.return_value = mock_rbac_response

    # Create ungrouped group
    group = db_create_group("ungrouped", ungrouped=True)
    group_id = str(group.id)
    orig_modified_on = group.modified_on
    patch_doc = {"name": "modified_group"}

    # Try to edit name of ungrouped group
    response_status, _ = api_patch_group(group_id, patch_doc)
    assert_response_status(response_status, 400)
    retrieved_group = db_get_group_by_id(group_id)

    assert retrieved_group.name == "ungrouped"
    assert retrieved_group.modified_on == orig_modified_on

    assert event_producer.write_event.call_count == 0


@pytest.mark.usefixtures("event_producer")
@pytest.mark.parametrize("patch_name", ["existing_group", "EXISTING_GROUP"])
def test_patch_group_existing_name_same_org(db_create_group, db_get_group_by_id, api_patch_group, patch_name):
    """
    Test that groups can be updated to have the same name as another group
    after the Kessel Phase 0 migration is complete.
    """
    # Create 2 groups
    existing_group = db_create_group("existing_group")
    existing_group_id = existing_group.id
    group_to_update = db_create_group("another_group")
    group_to_update_id = group_to_update.id
    orig_modified_on = group_to_update.modified_on

    # Update the second group to have the same name as the first group
    response_status, response_data = api_patch_group(group_to_update_id, {"name": patch_name})

    # Should succeed when Kessel Phase 0 migration is complete
    assert_response_status(response_status, 200)

    # Verify the group was updated successfully
    updated_group = db_get_group_by_id(group_to_update_id)
    assert updated_group.name == patch_name
    assert updated_group.modified_on > orig_modified_on

    # Verify the response data
    assert_group_response(response_data, updated_group, 0)

    # Verify the original group is unchanged
    original_group = db_get_group_by_id(existing_group_id)
    assert original_group.name == "existing_group"

    # Both groups should now have the same name (case-insensitive match)
    assert updated_group.name.lower() == original_group.name.lower()


@pytest.mark.usefixtures("enable_kessel", "enable_rbac")
@pytest.mark.parametrize("kessel_response_status", [400, 401, 403, 404])
def test_patch_group_kessel_workspace_same_name_error(
    db_create_group, db_get_group_by_id, api_patch_group, kessel_response_status, mocker
):
    """
    Test that patching a group fails when the Kessel API request returns a 4xx error.
    This includes 404 to verify workspace-not-found scenarios are handled correctly.
    """
    # Create 2 groups
    existing_group = db_create_group("original_group_name")
    existing_group_id = existing_group.id
    original_modified_on = existing_group.modified_on

    # Mock RBAC permissions to allow request
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")
    mock_rbac_response = create_mock_rbac_response(
        "tests/helpers/rbac-mock-data/inv-groups-write-resource-defs-template.json"
    )
    get_rbac_permissions_mock.return_value = mock_rbac_response

    mocker.patch(
        "requests.Session.patch",
        new=lambda self, url, **kwargs: mocked_patch_workspace_name_exists(
            kessel_response_status, self, url, **kwargs
        ),
    )

    # Mock the metrics context manager bc we don't care about it here
    with mock.patch("lib.middleware.outbound_http_response_time") as mock_metric:
        mock_metric.labels.return_value.time.return_value = contextlib.nullcontext()

        response_status, response_data = api_patch_group(existing_group_id, {"name": "new_group_name"})

        # Should return the expected error status
        assert_response_status(response_status, kessel_response_status)

    # Verify the original group is unchanged
    original_group = db_get_group_by_id(existing_group_id)
    assert original_group.name == "original_group_name"
    assert original_group.modified_on == original_modified_on


@pytest.mark.usefixtures("enable_kessel")
@pytest.mark.parametrize(
    "invalid_host_scenario",
    [
        "single_nonexistent",  # PATCH with only non-existent host ID
        "mixed_valid_invalid",  # PATCH with mix of valid and invalid host IDs
    ],
)
def test_patch_group_with_invalid_hosts(
    db_create_group_with_hosts,
    db_create_host,
    db_get_hosts_for_group,
    db_get_group_by_id,
    api_patch_group,
    event_producer,
    mocker,
    invalid_host_scenario,
):
    """
    Test that patching a group with invalid host IDs fails and leaves the group unchanged
    when Kessel is enabled.

    This is a regression test for the bug where failed PATCH operations would incorrectly
    clear host-group associations due to premature database flushes before validation completed.

    Scenarios:
    - single_nonexistent: PATCH with only a non-existent host ID
    - mixed_valid_invalid: PATCH with a mix of valid and invalid host IDs

    Expected behavior:
    - PATCH returns 400 error
    - Group retains original host associations (no hosts removed)
    - Group modified_on timestamp unchanged
    - No events produced
    """
    # Mock the event producer
    mocker.patch.object(event_producer, "write_event")

    # Create group with 3 hosts
    group = db_create_group_with_hosts("test_group", 3)
    group_id = group.id
    orig_modified_on = group.modified_on

    # Verify the group has 3 hosts initially
    initial_hosts = db_get_hosts_for_group(group_id)
    assert len(initial_hosts) == 3

    # Preserve exact original membership, not merely its size.
    existing_host_ids = [str(h.id) for h in initial_hosts]

    # Generate invalid host ID
    invalid_host_id = generate_uuid()

    # Build patch list based on scenario
    if invalid_host_scenario == "single_nonexistent":
        patch_host_ids = [invalid_host_id]
    elif invalid_host_scenario == "mixed_valid_invalid":
        # Retain one member and attempt an addition/removal around the missing ID.
        patch_host_ids = [existing_host_ids[0], invalid_host_id, str(db_create_host().id)]

    # Attempt to patch the group with invalid host ID(s)
    response_status, response_data = api_patch_group(group_id, {"host_ids": patch_host_ids})

    # The patch should fail with a 400 error
    assert_response_status(response_status, 400)
    assert str(invalid_host_id) in response_data["detail"]
    assert "not find" in response_data["detail"]

    # Verify that the group still has the original 3 hosts (unchanged)
    assert {str(host.id) for host in db_get_hosts_for_group(group_id)} == set(existing_host_ids)

    # Verify that the group's modified_on timestamp hasn't changed
    retrieved_group = db_get_group_by_id(group_id)
    assert retrieved_group.name == "test_group"
    assert retrieved_group.modified_on == orig_modified_on

    # Verify that no events were produced
    assert event_producer.write_event.call_count == 0


@pytest.mark.usefixtures("enable_kessel")
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="RHINENG-34065: RBAC rename precedes host validation")
def test_patch_group_with_missing_host_does_not_rename_workspace(db_create_group, api_patch_group, mocker):
    group = db_create_group("test_group")
    patch_rbac_workspace = mocker.patch("api.group.patch_rbac_workspace")
    api_patch_group(group.id, {"name": "must_not_be_applied", "host_ids": [generate_uuid()]})
    patch_rbac_workspace.assert_not_called()


@pytest.fixture
def group_patch_target(db_create_group_with_hosts, db_get_group_by_id, db_get_hosts_for_group, event_producer, mocker):
    """One populated target shared by the non-mutating validation probes in each test."""
    group = db_create_group_with_hosts("original_group", 2)
    group_id = group.id
    host_ids = {host.id for host in db_get_hosts_for_group(group_id)}
    modified = group.modified_on
    write_event = mocker.patch.object(event_producer, "write_event")

    def assert_unchanged():
        retrieved = db_get_group_by_id(group_id)
        assert retrieved.name == "original_group"
        assert retrieved.modified_on == modified
        assert {host.id for host in db_get_hosts_for_group(group_id)} == host_ids
        write_event.assert_not_called()

    return group_id, assert_unchanged


def test_patch_group_invalid_name_type(group_patch_target, api_patch_group, subtests):
    group_id, assert_unchanged = group_patch_target
    for name in ([], {}, ["a"]):
        with subtests.test(name=name):
            status, body = api_patch_group(group_id, {"name": name})
            assert_response_status(status, 400)
            assert "name" in body["detail"]
            assert "string" in body["detail"]
            assert_unchanged()


def test_patch_group_invalid_host_ids(
    group_patch_target, db_create_host, db_get_hosts_for_group, api_patch_group, subtests
):
    group_id, assert_unchanged = group_patch_target
    uuid = str(generate_uuid())
    valid_ids = [str(db_get_hosts_for_group(group_id)[0].id), str(db_create_host().id)]
    cases = [
        (uuid, "host_ids", "array"),
        ([[uuid]], "host_ids.0", "string"),
        ([uuid[:35]], "host_ids.0", "does not match"),
        ([uuid + "a"], "host_ids.0", "does not match"),
        ([uuid.replace("-", "_")], "host_ids.0", "does not match"),
        ([uuid.replace("-", "")], "host_ids.0", "uuid"),
        (["x" * 36], "host_ids.0", "does not match"),
        (None, "host_ids", "null"),
        ([None], "host_ids.0", "string"),
        (123, "host_ids", "array"),
        ([123], "host_ids.0", "string"),
        (False, "host_ids", "array"),
        ([False], "host_ids.0", "string"),
        ([valid_ids[0], "bad-host-id", valid_ids[1]], "host_ids.1", "does not match"),
    ]
    for host_ids, field, reason in cases:
        with subtests.test(host_ids=host_ids):
            status, body = api_patch_group(group_id, {"name": "must_not_be_applied", "host_ids": host_ids})
            assert_response_status(status, 400)
            assert field in body["detail"]
            assert reason in body["detail"]
            if field == "host_ids.1":
                assert "bad-host-id" in body["detail"]
            assert_unchanged()


def test_patch_group_unknown_fields(
    group_patch_target, db_create_host, db_get_hosts_for_group, api_patch_group, subtests
):
    group_id, assert_unchanged = group_patch_target
    host_ids = [str(db_get_hosts_for_group(group_id)[0].id), str(db_create_host().id)]
    for field in ("id", "account", "created_on", "modified_on", "field123"):
        with subtests.test(field=field):
            status, body = api_patch_group(
                group_id, {"name": "must_not_be_applied", "host_ids": host_ids, field: "value"}
            )
            assert_response_status(status, 400)
            assert field in body["detail"]
            assert "Unknown field" in body["detail"]
            assert_unchanged()


def test_patch_group_without_data(group_patch_target, flask_client, subtests):
    group_id, assert_unchanged = group_patch_target
    headers = {"x-rh-identity": to_auth_header(Identity(obj=USER_IDENTITY)), "Content-Type": "application/json"}
    for content, reason in ((None, "required"), ("null", "must not be empty"), ("{}", "cannot be empty")):
        with subtests.test(content=content):
            response = flask_client.patch(f"{GROUP_URL}/{group_id}", content=content, headers=headers)
            assert response.status_code == 400
            assert reason in response.json()["detail"]
            assert_unchanged()


def test_patch_group_invalid_paths(group_patch_target, api_patch_group, api_get, subtests):
    _, assert_unchanged = group_patch_target
    status, before = api_get(GROUP_URL)
    assert_response_status(status, 200)
    uuid = str(generate_uuid())
    invalid_ids = [
        "[]",
        "{}",
        str([uuid]),
        uuid.replace("-", "_"),
        uuid.replace("-", "."),
        uuid.replace("-", " "),
        uuid[:10],
        uuid[:23],
        uuid[:35],
        uuid + "a",
        "f8c1684c-aáe7-4463-8cf4-773cc668862c",
        "f8c1684c-a$e7-4463-8cf4-773cc668862c",
        "f8c1684c-aae7-4463-8cf4-773cc6-68862",
    ]
    cases = [(group_id, 400, "does not match") for group_id in invalid_ids]
    cases += [(uuid.replace("-", ""), 400, "uuid"), (uuid, 404, "not found"), (uuid.upper(), 404, "not found")]
    for group_id, expected_status, reason in cases:
        with subtests.test(group_id=group_id):
            status, body = api_patch_group(group_id, {"name": "valid_name", "host_ids": []})
            assert_response_status(status, expected_status)
            assert reason in (str(body.get("detail", "")) + str(body.get("title", ""))).lower()
            if expected_status == 400:
                assert group_id in body["detail"]
            status, after = api_get(GROUP_URL)
            assert_response_status(status, 200)
            assert after["total"] == before["total"]
            assert_unchanged()


def test_patch_group_empty_id(group_patch_target, api_patch, api_get, subtests):
    _, assert_unchanged = group_patch_target
    status, before = api_get(GROUP_URL)
    assert_response_status(status, 200)
    for url in (GROUP_URL, f"{GROUP_URL}/"):
        with subtests.test(url=url):
            status, body = api_patch(url, {"name": "valid_name", "host_ids": []})
            assert_response_status(status, 405)
            assert "method not allowed" in body["detail"].lower()
            status, after = api_get(GROUP_URL)
            assert_response_status(status, 200)
            assert after["total"] == before["total"]
            assert_unchanged()


def test_patch_group_unchanged_data(
    db_create_group_with_hosts,
    db_get_hosts_for_group,
    db_get_group_by_id,
    api_patch_group,
    event_producer,
    mocker,
    subtests,
):
    mocker.patch.object(event_producer, "write_event")
    for num_hosts in (0, 3):
        group = db_create_group_with_hosts(f"unchanged_group_{num_hosts}", num_hosts)
        group_id, name = group.id, group.name
        host_ids = {str(host.id) for host in db_get_hosts_for_group(group_id)}
        for patch in ({"name": name}, {"host_ids": list(host_ids)}, {"name": name, "host_ids": list(host_ids)}):
            with subtests.test(num_hosts=num_hosts, fields=list(patch)):
                status, body = api_patch_group(group_id, patch)
                assert_response_status(status, 200)
                assert body["id"] == str(group_id)
                assert body["name"] == name
                assert body["host_count"] == num_hosts
                assert db_get_group_by_id(group_id).name == name
                assert {str(host.id) for host in db_get_hosts_for_group(group_id)} == host_ids


def test_patch_group_strips_whitespace(db_create_group, db_get_group_by_id, api_patch_group, event_producer, mocker):
    mocker.patch.object(event_producer, "write_event")
    group_id = db_create_group("original_group").id
    status, body = api_patch_group(group_id, {"name": " normalized group "})
    assert_response_status(status, 200)
    assert body["name"] == "normalized group"
    assert db_get_group_by_id(group_id).name == "normalized group"


# ============================================================================
# Kessel Phase 1 permission check tests for patch_group_by_id
# ============================================================================


def _deny_permission(denied_permission):
    """Return a side_effect for check_access that denies a specific permission and allows all others."""
    from http import HTTPStatus

    from flask import abort

    def _side_effect(permission, ids=None):  # noqa: ARG001
        if permission is denied_permission:
            abort(HTTPStatus.FORBIDDEN)
        return None

    return _side_effect


@pytest.mark.usefixtures("mock_rbac_v2_middleware")
def test_patch_group_rename_forbidden_without_workspace_edit(
    mocker,
    api_patch_group,
    db_create_group,
    db_get_group_by_id,
    event_producer,
    audit_output,
):
    """Renaming a group should return 403 when the user lacks workspace edit permission."""
    mocker.patch.object(event_producer, "write_event")

    from app.auth.rbac import KesselResourceTypes

    group = db_create_group("old_name")
    group_id = str(group.id)

    check_permission = mocker.patch(
        "lib.middleware.get_kessel_filter", return_value=(False, {"unauthorized_ids": [group_id]})
    )

    response_status, _ = api_patch_group(group_id, {"name": "new_name"})

    assert_response_status(response_status, 403)
    assert check_permission.call_args.args[1:] == (KesselResourceTypes.WORKSPACE.edit, [group_id])
    assert db_get_group_by_id(group_id).name == "old_name"
    assert event_producer.write_event.call_count == 0
    (event,) = map(json.loads, audit_output.getvalue().splitlines())
    assert (event["resource_type"], event["resource_id"]) == ("workspace", group_id)


@pytest.mark.usefixtures("enable_kessel")
def test_patch_group_assign_hosts_forbidden_without_workspace_move_host(
    mocker,
    api_patch_group,
    db_create_group,
    db_create_host,
    db_get_hosts_for_group,
    event_producer,
):
    """Assigning hosts to a group should return 403 when the user lacks workspace move_host permission."""
    mocker.patch.object(event_producer, "write_event")

    from app.auth.rbac import KesselResourceTypes

    group = db_create_group("test_group")
    group_id = str(group.id)
    host_id = str(db_create_host().id)

    mocker.patch("api.group.is_rbac_v2_enabled", return_value=True)
    mocker.patch("api.group.check_access", side_effect=_deny_permission(KesselResourceTypes.WORKSPACE.move_host))

    response_status, _ = api_patch_group(group_id, {"host_ids": [host_id]})

    assert_response_status(response_status, 403)
    assert len(db_get_hosts_for_group(group_id)) == 0
    assert event_producer.write_event.call_count == 0


@pytest.mark.usefixtures("enable_kessel")
def test_patch_group_rename_and_hosts_forbidden_without_workspace_edit(
    mocker,
    api_patch_group,
    db_create_group,
    db_create_host,
    db_get_group_by_id,
    db_get_hosts_for_group,
    event_producer,
):
    """Patching both name and hosts should return 403 when the user lacks edit permission,
    even if they have move_host permission, because edit is checked first."""
    mocker.patch.object(event_producer, "write_event")

    from app.auth.rbac import KesselResourceTypes

    group = db_create_group("old_name")
    group_id = str(group.id)
    host_id = str(db_create_host().id)

    mocker.patch("api.group.is_rbac_v2_enabled", return_value=True)
    mocker.patch("api.group.check_access", side_effect=_deny_permission(KesselResourceTypes.WORKSPACE.edit))

    response_status, _ = api_patch_group(group_id, {"name": "new_name", "host_ids": [host_id]})

    assert_response_status(response_status, 403)
    assert db_get_group_by_id(group_id).name == "old_name"
    assert len(db_get_hosts_for_group(group_id)) == 0
    assert event_producer.write_event.call_count == 0


@pytest.mark.usefixtures("enable_kessel")
def test_patch_group_rename_and_hosts_forbidden_without_workspace_move_host(
    mocker,
    api_patch_group,
    db_create_group,
    db_create_host,
    db_get_group_by_id,
    db_get_hosts_for_group,
    event_producer,
):
    """Patching both name and hosts should return 403 when the user has edit but lacks move_host."""
    mocker.patch.object(event_producer, "write_event")
    mocker.patch("api.group.patch_rbac_workspace")

    from app.auth.rbac import KesselResourceTypes

    group = db_create_group("old_name")
    group_id = str(group.id)
    host_id = str(db_create_host().id)

    mocker.patch("api.group.is_rbac_v2_enabled", return_value=True)
    mocker.patch("api.group.check_access", side_effect=_deny_permission(KesselResourceTypes.WORKSPACE.move_host))

    response_status, _ = api_patch_group(group_id, {"name": "new_name", "host_ids": [host_id]})

    assert_response_status(response_status, 403)
    assert db_get_group_by_id(group_id).name == "old_name"
    assert len(db_get_hosts_for_group(group_id)) == 0
    assert event_producer.write_event.call_count == 0


@pytest.mark.usefixtures("enable_kessel")
def test_patch_group_rename_succeeds_with_workspace_edit(
    mocker,
    api_patch_group,
    db_create_group,
    db_get_group_by_id,
    event_producer,
):
    """Renaming a group should succeed when the user has workspace edit permission."""
    mocker.patch.object(event_producer, "write_event")
    mocker.patch("api.group.patch_rbac_workspace")

    from app.auth.rbac import KesselResourceTypes

    group = db_create_group("old_name")
    group_id = str(group.id)

    mocker.patch("api.group.is_rbac_v2_enabled", return_value=True)
    mocker.patch("api.group.check_access", side_effect=_deny_permission(KesselResourceTypes.WORKSPACE.move_host))
    mocker.patch(
        "api.group.get_rbac_workspace_by_id",
        return_value={
            "id": group_id,
            "name": "new_name",
            "type": "standard",
            "created": "2020-01-01T00:00:00+00:00",
            "modified": "2020-01-01T00:00:00+00:00",
        },
    )

    response_status, _ = api_patch_group(group_id, {"name": "new_name"})

    assert_response_status(response_status, 200)
    assert db_get_group_by_id(group_id).name == "new_name"


@pytest.mark.usefixtures("enable_kessel")
def test_patch_group_assign_hosts_succeeds_with_workspace_move_host(
    mocker,
    api_patch_group,
    db_create_group,
    db_create_host,
    db_get_hosts_for_group,
    event_producer,
):
    """Assigning hosts should succeed when the user has workspace move_host permission."""
    mocker.patch.object(event_producer, "write_event")

    from app.auth.rbac import KesselResourceTypes

    group = db_create_group("test_group")
    db_create_group("ungrouped", ungrouped=True)
    group_id = str(group.id)
    host_id = str(db_create_host().id)

    mocker.patch("api.group.is_rbac_v2_enabled", return_value=True)
    mocker.patch("api.group.check_access", side_effect=_deny_permission(KesselResourceTypes.WORKSPACE.edit))
    mocker.patch(
        "api.group.get_rbac_workspace_by_id",
        return_value={
            "id": group_id,
            "name": "test_group",
            "type": "standard",
            "created": "2020-01-01T00:00:00+00:00",
            "modified": "2020-01-01T00:00:00+00:00",
        },
    )

    response_status, _ = api_patch_group(group_id, {"host_ids": [host_id]})

    assert_response_status(response_status, 200)
    assert str(db_get_hosts_for_group(group_id)[0].id) == host_id


@pytest.mark.usefixtures("enable_kessel")
def test_patch_group_rename_and_move_hosts_succeeds_with_workspace_permissions(
    mocker,
    api_patch_group,
    db_create_group,
    db_create_host,
    db_get_hosts_for_group,
    event_producer,
):
    """Assigning hosts and renaming should succeed when the user has both permissions."""
    mocker.patch.object(event_producer, "write_event")
    mocker.patch("api.group.patch_rbac_workspace")

    group = db_create_group("test_group")
    db_create_group("ungrouped", ungrouped=True)
    group_id = str(group.id)
    host_id = str(db_create_host().id)

    mocker.patch("api.group.is_rbac_v2_enabled", return_value=True)
    mocker.patch("api.group.check_access", return_value=None)
    mocker.patch(
        "api.group.get_rbac_workspace_by_id",
        return_value={
            "id": group_id,
            "name": "new_name",
            "type": "standard",
            "created": "2020-01-01T00:00:00+00:00",
            "modified": "2020-01-01T00:00:00+00:00",
        },
    )

    response_status, _ = api_patch_group(group_id, {"name": "new_name", "host_ids": [host_id]})

    assert_response_status(response_status, 200)
    assert str(db_get_hosts_for_group(group_id)[0].id) == host_id


def test_patch_group_no_permission_checks_when_platform_rbac_workspaces_disabled(
    mocker,
    api_patch_group,
    db_create_group,
    db_get_group_by_id,
    event_producer,
):
    """When hbi.rbac-v2 is disabled, renaming should succeed without any Kessel permission checks."""
    mocker.patch.object(event_producer, "write_event")

    group = db_create_group("old_name")
    group_id = str(group.id)

    response_status, _ = api_patch_group(group_id, {"name": "new_name"})

    assert_response_status(response_status, 200)
    assert db_get_group_by_id(group_id).name == "new_name"


@pytest.mark.usefixtures("enable_kessel", "event_producer")
def test_patch_group_response_uses_rbac_workspace_when_rbac_v2_enabled(
    mocker,
    api_patch_group,
    db_create_group,
    db_create_host,
    event_producer,
):
    """PATCH response should use RBAC workspace metadata when RBAC v2 groups are enabled."""
    mocker.patch.object(event_producer, "write_event")
    mocker.patch("api.group.is_rbac_v2_enabled", return_value=True)

    # Ungrouped workspace must exist in DB so patch_group does not call the RBAC ungrouped-creation API.
    db_create_group("ungrouped_for_patch_rbac_v2", ungrouped=True)
    group = db_create_group("patch_rbac_v2_response")
    group_id = str(group.id)
    host_id = str(db_create_host().id)

    # Deliberately differ from the DB row so the response must come from RBAC.
    rbac_created = "2020-01-01T00:00:00+00:00"
    rbac_modified = "2030-05-05T10:20:30+00:00"
    workspace_payload = {
        "id": group_id,
        "name": "patch_rbac_v2_response",
        "created": rbac_created,
        "modified": rbac_modified,
        "type": "standard",
    }
    # Patch at middleware layer so the handler uses the same binding as production (import-time reference).
    mocker.patch(
        "lib.middleware.get_rbac_workspaces_by_ids",
        return_value=[workspace_payload],
    )

    response_status, response_data = api_patch_group(group_id, {"host_ids": [host_id]})

    assert_response_status(response_status, 200)
    assert parser.isoparse(response_data["created"]) == parser.isoparse(rbac_created)
    # Host-only changes must not manufacture a newer RBAC workspace timestamp.
    assert parser.isoparse(response_data["updated"]) == parser.isoparse(rbac_modified)
    org_id = USER_IDENTITY["org_id"]
    account = USER_IDENTITY["account_number"]
    host_counts = get_host_counts_batch(org_id, [group_id])
    expected = serialize_rbac_workspace_with_host_count(
        workspace_payload,
        org_id,
        account,
        host_counts.get(group_id, 0),
    )
    assert response_data == expected
