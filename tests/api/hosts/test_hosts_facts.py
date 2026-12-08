import json

import pytest

from app.models import db
from tests.helpers.api_utils import HOST_WRITE_ALLOWED_RBAC_RESPONSE_FILES
from tests.helpers.api_utils import HOST_WRITE_PROHIBITED_RBAC_RESPONSE_FILES
from tests.helpers.api_utils import RBACFilterOperation
from tests.helpers.api_utils import assert_error_response
from tests.helpers.api_utils import assert_response_status
from tests.helpers.api_utils import build_facts_url
from tests.helpers.api_utils import build_id_list_for_url
from tests.helpers.api_utils import create_custom_rbac_response
from tests.helpers.api_utils import create_mock_rbac_response
from tests.helpers.api_utils import get_id_list_from_hosts
from tests.helpers.db_utils import DB_FACTS
from tests.helpers.db_utils import DB_FACTS_NAMESPACE
from tests.helpers.db_utils import DB_NEW_FACTS
from tests.helpers.db_utils import db_host
from tests.helpers.db_utils import get_expected_facts_after_update
from tests.helpers.mq_utils import assert_patch_event_is_valid
from tests.helpers.mq_utils import host_event_snapshot
from tests.helpers.test_utils import SYSTEM_IDENTITY
from tests.helpers.test_utils import generate_uuid
from tests.helpers.test_utils import get_staleness_timestamps


@pytest.mark.usefixtures("event_producer_mock")
def test_replace_facts_to_multiple_hosts_with_branch_id(db_create_multiple_hosts, db_get_hosts, api_put):
    created_hosts = db_create_multiple_hosts(how_many=2, extra_data={"facts": DB_FACTS})

    host_id_list = get_id_list_from_hosts(created_hosts)
    facts_url = build_facts_url(host_list_or_id=created_hosts, namespace=DB_FACTS_NAMESPACE, query="?branch_id=1234")

    response_status, _ = api_put(facts_url, DB_NEW_FACTS)
    assert_response_status(response_status, expected_status=200)

    expected_facts = get_expected_facts_after_update("replace", DB_FACTS_NAMESPACE, DB_FACTS, DB_NEW_FACTS)

    for host in db_get_hosts(host_id_list):
        assert host.facts == expected_facts


def test_replace_facts_to_multiple_hosts_including_nonexistent_host(db_create_multiple_hosts, api_put):
    created_hosts = db_create_multiple_hosts(how_many=2, extra_data={"facts": DB_FACTS})

    url_host_id_list = f"{build_id_list_for_url(created_hosts)},{generate_uuid()},{generate_uuid()}"
    facts_url = build_facts_url(host_list_or_id=url_host_id_list, namespace=DB_FACTS_NAMESPACE)

    response_status, _ = api_put(facts_url, DB_NEW_FACTS)

    assert_response_status(response_status, expected_status=404)


@pytest.mark.usefixtures("event_producer_mock")
def test_replace_facts_to_multiple_hosts_with_empty_key_value_pair(db_create_multiple_hosts, db_get_hosts, api_put):
    new_facts = {}

    created_hosts = db_create_multiple_hosts(how_many=2, extra_data={"facts": DB_FACTS})

    host_id_list = get_id_list_from_hosts(created_hosts)
    facts_url = build_facts_url(host_list_or_id=created_hosts, namespace=DB_FACTS_NAMESPACE)

    # Set the value in the namespace to an empty fact set
    response_status, _ = api_put(facts_url, new_facts)
    assert_response_status(response_status, expected_status=200)

    expected_facts = get_expected_facts_after_update("replace", DB_FACTS_NAMESPACE, DB_FACTS, new_facts)

    assert all(host.facts == expected_facts for host in db_get_hosts(host_id_list))


def test_replace_facts_to_namespace_that_does_not_exist(db_create_multiple_hosts, api_put, event_producer_mock):
    new_facts = {"new": "fact"}

    created_hosts = db_create_multiple_hosts(how_many=2, extra_data={"facts": DB_FACTS})

    facts_url = build_facts_url(host_list_or_id=created_hosts, namespace="imanonexistentnamespace")

    response_status, data = api_put(facts_url, new_facts)
    assert_response_status(response_status, expected_status=404)
    assert "number of hosts" in data.lower()
    assert event_producer_mock.events == []


def test_replace_facts_without_fact_dict(api_put):
    facts_url = build_facts_url(generate_uuid(), DB_FACTS_NAMESPACE)
    response_status, response_data = api_put(facts_url, None)

    assert_error_response(response_data, expected_status=400, expected_detail="Request body must not be empty")


def test_replace_facts_on_multiple_hosts(
    db_create_multiple_hosts, db_get_hosts, api_put, event_producer_mock, event_datetime_mock
):
    created_hosts = db_create_multiple_hosts(
        hosts=[db_host(facts={"ns1": {"old": "remove"}, "other": {"keep": "me"}}) for _ in range(2)]
    )
    originals = {str(host.id): (host_event_snapshot(host), host.modified_on, host) for host in created_hosts}

    host_id_list = get_id_list_from_hosts(created_hosts)
    facts_url = build_facts_url(host_list_or_id=created_hosts, namespace=DB_FACTS_NAMESPACE)

    response_status, _ = api_put(facts_url, DB_NEW_FACTS)
    assert_response_status(response_status, expected_status=200)

    expected_facts = {"ns1": DB_NEW_FACTS, "other": {"keep": "me"}}

    assert all(host.facts == expected_facts for host in db_get_hosts(host_id_list))
    assert len(event_producer_mock.events) == 2
    assert {record.key for record in event_producer_mock.events} == set(originals)
    for record in event_producer_mock.events:
        expected, previous, host = originals[record.key]
        expected["facts"] = [
            {"namespace": "ns1", "facts": DB_NEW_FACTS},
            {"namespace": "other", "facts": {"keep": "me"}},
        ]
        assert_patch_event_is_valid(
            host, record, None, event_datetime_mock, expected_host=expected, updated_after=previous
        )


@pytest.mark.usefixtures("event_producer_mock")
def test_replace_empty_facts_on_multiple_hosts(db_create_multiple_hosts, db_get_hosts, api_put):
    new_facts = {}

    created_hosts = db_create_multiple_hosts(how_many=2, extra_data={"facts": DB_FACTS})

    host_id_list = get_id_list_from_hosts(created_hosts)
    facts_url = build_facts_url(host_list_or_id=created_hosts, namespace=DB_FACTS_NAMESPACE)

    response_status, _ = api_put(facts_url, new_facts)
    assert_response_status(response_status, expected_status=200)

    expected_facts = get_expected_facts_after_update("replace", DB_FACTS_NAMESPACE, DB_FACTS, new_facts)

    assert all(host.facts == expected_facts for host in db_get_hosts(host_id_list))

    response_status, _ = api_put(facts_url, DB_NEW_FACTS)
    assert_response_status(response_status, expected_status=200)

    expected_facts = get_expected_facts_after_update("replace", DB_FACTS_NAMESPACE, DB_FACTS, DB_NEW_FACTS)

    assert all(host.facts == expected_facts for host in db_get_hosts(host_id_list))


@pytest.mark.system_culling
def test_replace_facts_on_multiple_culled_hosts(db_create_multiple_hosts, api_put, db_create_staleness_culling):
    """Culled hosts are excluded via compute-on-read (``last_check_in`` + org delete window)."""
    db_create_staleness_culling(
        conventional_time_to_stale=1,
        conventional_time_to_stale_warning=1,
        conventional_time_to_delete=1,
    )

    created_hosts = db_create_multiple_hosts(how_many=2, extra_data={"facts": DB_FACTS})

    culled_last_check_in = get_staleness_timestamps()["culled"]
    for host in created_hosts:
        host.last_check_in = culled_last_check_in
    db.session.commit()

    facts_url = build_facts_url(host_list_or_id=created_hosts, namespace=DB_FACTS_NAMESPACE)

    # Try to replace the facts on hosts that are culled by last_check_in
    response_status, _ = api_put(facts_url, DB_NEW_FACTS)
    assert_response_status(response_status, expected_status=404)


@pytest.mark.usefixtures("enable_rbac", "event_producer_mock")
def test_put_facts_with_RBAC_allowed(subtests, mocker, api_put, db_create_host):
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")

    for response_file in HOST_WRITE_ALLOWED_RBAC_RESPONSE_FILES:
        mock_rbac_response = create_mock_rbac_response(response_file)
        host = db_create_host(extra_data={"facts": DB_FACTS})
        url = build_facts_url(host_list_or_id=host.id, namespace=DB_FACTS_NAMESPACE)

        with subtests.test():
            get_rbac_permissions_mock.return_value = mock_rbac_response

            response_status, _ = api_put(url, DB_NEW_FACTS)

            assert_response_status(response_status, 200)


@pytest.mark.usefixtures("enable_rbac", "event_producer_mock")
def test_put_facts_with_RBAC_allowed_specific_groups(
    mocker, api_put, db_create_host, db_create_group, db_create_host_group_assoc
):
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")

    # Create group and add host to it
    group_id = str(db_create_group("testGroup_facts").id)
    host = db_create_host(extra_data={"facts": DB_FACTS})
    db_create_host_group_assoc(host.id, group_id)

    url = build_facts_url(host_list_or_id=host.id, namespace=DB_FACTS_NAMESPACE)

    get_rbac_permissions_mock.return_value = create_custom_rbac_response([group_id], RBACFilterOperation.IN, "write")

    response_status, _ = api_put(url, DB_NEW_FACTS)

    assert_response_status(response_status, 200)


@pytest.mark.usefixtures("enable_rbac", "event_producer_mock")
def test_put_facts_with_RBAC_denied(subtests, mocker, api_put, db_create_host, db_get_host):
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")

    updated_facts = {"updatedfact1": "updatedvalue1", "updatedfact2": "updatedvalue2"}

    for response_file in HOST_WRITE_PROHIBITED_RBAC_RESPONSE_FILES:
        mock_rbac_response = create_mock_rbac_response(response_file)
        host = db_create_host(extra_data={"facts": DB_FACTS})
        url = build_facts_url(host_list_or_id=host.id, namespace=DB_FACTS_NAMESPACE)

        with subtests.test():
            get_rbac_permissions_mock.return_value = mock_rbac_response

            response_status, _ = api_put(url, updated_facts)

            assert_response_status(response_status, 403)

            assert db_get_host(host.id).facts[DB_FACTS_NAMESPACE] != updated_facts


@pytest.mark.usefixtures("enable_rbac", "event_producer_mock")
def test_put_facts_with_RBAC_denied_specific_groups(
    mocker,
    api_put,
    db_create_host,
    db_get_host,
    db_create_group,
    db_create_host_group_assoc,
    audit_output,
):
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")

    group_1_id = str(db_create_group("testGroup_facts_1").id)
    group_2_id = str(db_create_group("testGroup_facts_2").id)
    allowed_host = db_create_host(extra_data={"facts": DB_FACTS})
    denied_host = db_create_host(extra_data={"facts": DB_FACTS})
    db_create_host_group_assoc(allowed_host.id, group_1_id)
    db_create_host_group_assoc(denied_host.id, group_2_id)

    updated_facts = {"updatedfact1": "updatedvalue1", "updatedfact2": "updatedvalue2"}

    url = build_facts_url(host_list_or_id=[allowed_host, denied_host], namespace=DB_FACTS_NAMESPACE)

    get_rbac_permissions_mock.return_value = create_custom_rbac_response([group_1_id], RBACFilterOperation.IN, "write")

    response_status, _ = api_put(url, updated_facts)

    assert_response_status(response_status, 403)
    assert db_get_host(allowed_host.id).facts[DB_FACTS_NAMESPACE] != updated_facts
    assert db_get_host(denied_host.id).facts[DB_FACTS_NAMESPACE] != updated_facts
    (event,) = map(json.loads, audit_output.getvalue().splitlines())
    assert event["resource_type"] == "host"
    assert set(event["resource_id"].split(", ")) == {str(allowed_host.id), str(denied_host.id)}


@pytest.mark.usefixtures("enable_rbac", "event_producer_mock")
def test_put_facts_with_RBAC_bypassed_as_system(api_put, db_create_host):
    host = db_create_host(
        SYSTEM_IDENTITY,
        extra_data={"facts": DB_FACTS, "system_profile_facts": {"owner_id": SYSTEM_IDENTITY["system"].get("cn")}},
    )

    url = build_facts_url(host_list_or_id=host.id, namespace=DB_FACTS_NAMESPACE)

    response_status, _ = api_put(url, DB_NEW_FACTS, SYSTEM_IDENTITY)

    assert_response_status(response_status, 200)
