from collections.abc import Callable
from functools import partial
from typing import Any
from uuid import uuid4

import pytest
from iqe_library.rbac.v2 import RbacV2Client
from requests import Response

from integration_tests import TEST_RESOURCE_PREFIX
from integration_tests.utils.rest_api import InventoryAPI
from integration_tests.utils.user import TestUser

HBI_RBAC_V2_FLAG = "hbi.rbac-v2"


def _assert_workspace_ids(workspaces: list[dict[str, Any]], workspace_ids: list[str]) -> list[dict[str, Any]]:
    assert len(workspaces) == len(workspace_ids)
    assert {workspace["id"] for workspace in workspaces} == set(workspace_ids)
    return workspaces


def _assert_workspace(workspace: dict[str, Any], name: str, host_count: int) -> None:
    assert workspace["id"]
    assert workspace["name"] == name
    assert workspace["host_count"] == host_count


def _assert_unassigned_hosts(api: InventoryAPI, host_ids: list[str]) -> None:
    hosts = api.get_hosts_by_id(host_ids)
    assert {host["id"] for host in hosts} == set(host_ids)
    assert all(host["workspace"]["ungrouped"] for host in hosts)


def _workspace_prefix() -> str:
    return f"{TEST_RESOURCE_PREFIX}-{uuid4().hex}-"


@pytest.fixture(scope="module")
def workspace_host_ids(default_user: TestUser) -> list[str]:
    return [host["id"] for host in default_user.uploader.create_hosts(6)]


@pytest.fixture(scope="module")
def unassigned_host_ids(default_user: TestUser) -> list[str]:
    return [host["id"] for host in default_user.uploader.create_hosts(3)]


def _assert_workspace_types(user: TestUser, standard_ids: set[str]) -> None:
    api = user.hbi_api
    standard = api.get_all_workspaces(workspace_type="standard")
    assert len(standard) == len(standard_ids)
    assert {workspace["id"] for workspace in standard} == standard_ids
    assert all(not workspace["ungrouped"] for workspace in standard)

    ungrouped = api.get_all_workspaces(workspace_type="ungrouped-hosts")
    assert len(ungrouped) == 1
    (unassigned,) = ungrouped
    assert unassigned["ungrouped"] is True
    unassigned_id = unassigned["id"]
    assert unassigned_id not in standard_ids

    rbac = RbacV2Client(f"{user.base_url}/api/rbac", user.api_session)
    default_id = rbac.get_workspace_id("default")
    assert default_id != unassigned_id
    hbi_rbac_v2 = user.unleash.get_flag(HBI_RBAC_V2_FLAG, org_id=user.org_id)
    if hbi_rbac_v2 is not None and hbi_rbac_v2.enabled:
        assert default_id not in standard_ids

    expected_ids = standard_ids | {unassigned_id, default_id}
    all_types = api.get_all_workspaces(workspace_type="all")
    assert len(all_types) == len(expected_ids)
    assert {workspace["id"] for workspace in all_types} == expected_ids


def test_workspaces_lifecycle(default_user: TestUser, workspace_host_ids: list[str]) -> None:
    api = default_user.hbi_api
    workspace_prefix = _workspace_prefix()
    host_ids = workspace_host_ids

    # Check an empty list for this test's name prefix and record the unfiltered starting count.
    assert api.get_workspace_list(name=workspace_prefix) == []
    response = api.get_workspace_list_response(per_page=1)
    response.raise_for_status()
    initial_count = response.json()["total"]

    empty_name = f"{workspace_prefix}regional-west"
    populated_name = f"{workspace_prefix}regional-east"
    other_name = f"{workspace_prefix}other"
    empty = api.create_workspace(empty_name)
    populated = api.create_workspace(populated_name, host_ids[:3])
    other = api.create_workspace(other_name, [])
    _assert_workspace(empty, empty_name, 0)
    _assert_workspace(populated, populated_name, 3)
    _assert_workspace(other, other_name, 0)
    empty_id, populated_id, other_id = empty["id"], populated["id"], other["id"]

    for workspace in (empty, populated):
        assert api.get_workspaces_by_id([workspace["id"]]) == [workspace]

    selected_ids = [empty_id, populated_id]
    by_id = _assert_workspace_ids(api.get_workspaces_by_id(selected_ids), selected_ids)
    assert {workspace["id"]: workspace for workspace in by_id} == {empty_id: empty, populated_id: populated}

    listing = api.get_all_workspaces()
    assert len(listing) == initial_count + 3
    host_counts = {workspace["id"]: workspace["host_count"] for workspace in listing}
    assert {workspace_id: host_counts.get(workspace_id) for workspace_id in (empty_id, populated_id, other_id)} == {
        empty_id: 0,
        populated_id: 3,
        other_id: 0,
    }
    _assert_workspace_types(default_user, set(host_counts))

    name_part = f"{workspace_prefix.removeprefix(TEST_RESOURCE_PREFIX)}regional"
    for query in (name_part, name_part.upper()):
        matched = _assert_workspace_ids(api.get_workspace_list(name=query), selected_ids)
        assert {workspace["id"]: workspace for workspace in matched} == {empty_id: empty, populated_id: populated}

    # Move the first three hosts to the empty workspace, then add three more.
    members: list[str] = []
    for added_ids in (host_ids[:3], host_ids[3:]):
        members.extend(added_ids)
        updated = api.add_hosts_to_workspace(empty_id, added_ids)
        _assert_workspace(updated, empty_name, len(members))
        assert updated["id"] == empty_id
        assert {host["id"] for host in api.get_host_list(workspace_name=[empty_name])} == set(members)

    api.remove_hosts_from_workspace(empty_id, members[:2])
    api.wait_for_workspace(empty_id, empty_name, host_ids=members[2:])

    api.remove_hosts_from_workspace(empty_id, members[2:])
    api.wait_for_workspace(empty_id, empty_name, host_ids=[])

    # Put hosts in two workspaces before exercising removal across workspaces.
    _assert_workspace(api.patch_workspace(empty_id, host_ids=host_ids[:2]), empty_name, 2)
    _assert_workspace(api.patch_workspace(populated_id, host_ids=host_ids[2:]), populated_name, 4)

    api.remove_hosts_from_workspaces([host_ids[0], host_ids[2]])
    west_members = host_ids[1:2]
    populated_members = host_ids[3:]
    api.wait_for_workspace(empty_id, empty_name, host_ids=west_members)
    api.wait_for_workspace(populated_id, populated_name, host_ids=populated_members)

    # The API trims the outer whitespace from workspace names on create and rename.
    another_empty_name = f"{workspace_prefix}another-empty"
    another_empty = api.create_workspace(f" {another_empty_name} ")
    _assert_workspace(another_empty, another_empty_name, 0)
    for workspace, member_ids, send_host_ids in (
        (other, [], False),
        (another_empty, [], True),
        (empty, west_members, False),
        (populated, populated_members, True),
    ):
        renamed = f"{workspace['name']}-renamed"
        updated = api.patch_workspace(
            workspace["id"], name=f" {renamed} ", host_ids=member_ids if send_host_ids else None
        )
        _assert_workspace(updated, renamed, len(member_ids))
        assert updated["id"] == workspace["id"]
        assert {host["id"] for host in api.get_host_list(workspace_name=[renamed])} == set(member_ids)

    # Delete an empty workspace and a populated one; workspace deletion must preserve the hosts.
    for workspace_id in (other_id, populated_id):
        api.delete_workspaces([workspace_id])
        response = api.get_workspaces_by_id_response([workspace_id])
        assert response.status_code == 404, response.text
    assert {host["id"] for host in api.get_hosts_by_id(host_ids)} == set(host_ids)


def test_workspaces_delete_multiple(default_user: TestUser) -> None:
    api = default_user.hbi_api
    workspace_prefix = _workspace_prefix()
    keep, first, second = [api.create_workspace(f"{workspace_prefix}{index}") for index in range(3)]

    api.delete_workspaces([first["id"], second["id"]])
    _assert_workspace_ids(api.get_workspace_list(name=workspace_prefix), [keep["id"]])
    for removed in (first, second):
        response = api.get_workspaces_by_id_response([removed["id"]])
        assert response.status_code == 404, response.text


def test_workspaces_ordering_and_pagination(
    default_user: TestUser, workspace_host_ids: list[str], subtests: pytest.Subtests
) -> None:
    api = default_user.hbi_api
    workspace_prefix = _workspace_prefix()
    host_ids = workspace_host_ids
    members = [host_ids[:3], host_ids[3:5], host_ids[5:]]
    workspaces = []
    for index, suffix in enumerate("fcbeadgjih"):
        assigned = members[index] if index < len(members) else []
        name = f"{workspace_prefix}{suffix}"
        workspace = api.create_workspace(name, assigned)
        _assert_workspace(workspace, name, len(assigned))
        workspaces.append(workspace)

    # Update the earliest workspace in the data source used for reads and ordering.
    first = workspaces[0]
    hbi_rbac_v2 = default_user.unleash.get_flag(HBI_RBAC_V2_FLAG, org_id=default_user.org_id)
    if hbi_rbac_v2 is not None and hbi_rbac_v2.enabled:
        updated_name = f"{workspace_prefix}renamed"
        updated = api.patch_workspace(first["id"], name=updated_name)
    else:
        updated_name = first["name"]
        updated = api.patch_workspace(first["id"], host_ids=members[0])
    _assert_workspace(updated, updated_name, len(members[0]))
    assert updated["id"] == first["id"]
    assert updated["updated"] > max(workspace["updated"] for workspace in workspaces)
    workspaces[0] = updated

    expected_by_id = {workspace["id"]: workspace for workspace in workspaces}
    workspace_ids = set(expected_by_id)
    visible_ids = {workspace["id"] for workspace in api.get_all_workspaces()}
    assert workspace_ids <= visible_ids
    endpoints: dict[str, tuple[Callable[..., Response], set[str]]] = {
        "list": (api.get_workspace_list_response, visible_ids),
        "by_id": (partial(api.get_workspaces_by_id_response, list(expected_by_id)), workspace_ids),
    }
    per_page = 3
    for endpoint, (get_page, expected_ids) in endpoints.items():
        total = len(expected_ids)
        page_count = (total + per_page - 1) // per_page
        for order_by in ("name", "host_count", "updated"):
            for order_how in ("ASC", "DESC"):
                with subtests.test(endpoint=endpoint, order_by=order_by, order_how=order_how):
                    results = []
                    for page in range(1, page_count + 1):
                        response = get_page(page=page, per_page=per_page, order_by=order_by, order_how=order_how)
                        response.raise_for_status()
                        data = response.json()
                        assert data["page"] == page
                        assert data["per_page"] == per_page
                        assert data["total"] == total
                        expected_count = min(per_page, total - (page - 1) * per_page)
                        assert data["count"] == len(data["results"]) == expected_count
                        results.extend(data["results"])

                    found_ids = {workspace["id"] for workspace in results}
                    assert len(found_ids) == len(results)
                    assert found_ids == expected_ids
                    # Verify sort values for the workspaces created by this test.
                    test_workspaces = [workspace for workspace in results if workspace["id"] in workspace_ids]
                    values = [expected_by_id[workspace["id"]][order_by] for workspace in test_workspaces]
                    assert [workspace[order_by] for workspace in test_workspaces] == values
                    if order_by == "name":
                        values = [name.lower() for name in values]
                    assert values == sorted(values, reverse=order_how == "DESC")


def test_workspace_patch_change_hosts(default_user: TestUser, workspace_host_ids: list[str]) -> None:
    api = default_user.hbi_api
    name = f"{_workspace_prefix()}replace-hosts"
    workspace = api.create_workspace(name, workspace_host_ids[:3])
    workspace_id = workspace["id"]

    replacement_ids = workspace_host_ids[3:]
    updated = api.patch_workspace(workspace_id, host_ids=replacement_ids)
    _assert_workspace(updated, name, len(replacement_ids))
    assert updated["id"] == workspace_id


def test_workspaces_remove_unassigned_host(default_user: TestUser, unassigned_host_ids: list[str]) -> None:
    api = default_user.hbi_api
    host_id = unassigned_host_ids[0]
    (host,) = api.get_hosts_by_id([host_id])
    assert host["workspace"]["ungrouped"]

    response = api.remove_hosts_from_workspaces_response([host_id])
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "The provided hosts cannot be removed from the ungrouped-hosts group."

    results = api.get_host_list(insights_id=host["insights_id"], workspace_name=["Ungrouped Hosts"])
    assert [result["id"] for result in results] == [host_id]


@pytest.mark.parametrize("other_org", [False, True], ids=["own-org", "other-org"])
def test_workspaces_reject_org_id_in_request(
    default_user: TestUser,
    secondary_user: TestUser | None,
    workspace_host_ids: list[str],
    other_org: bool,
) -> None:
    assert secondary_user is not None, "Configure secondary_user for account isolation tests"
    api = default_user.hbi_api
    workspace_prefix = _workspace_prefix()
    host_ids = workspace_host_ids[:3]
    name = f"{workspace_prefix}original"
    workspace = api.create_workspace(name, host_ids)
    workspace_id = workspace["id"]
    org_id = secondary_user.org_id if other_org else default_user.org_id
    invalid_name = f"{workspace_prefix}invalid"

    response = api.create_workspace_response({"name": invalid_name, "host_ids": [], "org_id": org_id})
    assert response.status_code == 400, response.text
    assert "{'org_id': ['Unknown field.']}" in response.json()["detail"]

    response = api.patch_workspace_response(workspace_id, {"name": invalid_name, "org_id": org_id})
    assert response.status_code == 400, response.text
    assert "{'org_id': ['Unknown field.']}" in response.json()["detail"]

    response = api.add_hosts_to_workspace_response(workspace_id, {"org_id": org_id})
    assert response.status_code == 400, response.text
    assert "is not of type 'array'" in response.json()["detail"]

    api.wait_for_workspace(workspace_id, name, host_ids=host_ids)
    assert api.get_workspace_list(name=invalid_name) == []
    assert secondary_user.hbi_api.get_workspace_list(name=workspace_prefix) == []


def test_workspaces_are_isolated_between_accounts(
    default_user: TestUser,
    secondary_user: TestUser | None,
    workspace_host_ids: list[str],
    unassigned_host_ids: list[str],
) -> None:
    assert secondary_user is not None, "Configure secondary_user for account isolation tests"
    api = default_user.hbi_api
    secondary_api = secondary_user.hbi_api
    workspace_prefix = _workspace_prefix()
    own_hosts = workspace_host_ids[:2]
    foreign_hosts = [host["id"] for host in secondary_user.uploader.create_hosts(6)]
    foreign_members, unassigned_foreign_hosts = foreign_hosts[:3], foreign_hosts[3:]
    shared_name = f"{workspace_prefix}shared"
    foreign_only_name = f"{workspace_prefix}secondary-only"

    foreign = secondary_api.create_workspace(shared_name)
    foreign_only = secondary_api.create_workspace(foreign_only_name)
    own = api.create_workspace(shared_name)
    own_only = api.create_workspace(f"{workspace_prefix}primary-only")
    own_id, own_only_id = own["id"], own_only["id"]
    foreign_id, foreign_only_id = foreign["id"], foreign_only["id"]
    assert own_id != foreign_id

    # An ID lookup must fail if any requested workspace belongs to the other account.
    for ids in ([foreign_id], [own_id, foreign_id, own_only_id]):
        response = api.get_workspaces_by_id_response(ids)
        assert response.status_code == 404, response.text
    _assert_workspace_ids(api.get_workspaces_by_id([own_id, own_only_id]), [own_id, own_only_id])

    for with_hosts in (False, True):
        if with_hosts:
            _assert_workspace(api.patch_workspace(own_id, host_ids=own_hosts), shared_name, len(own_hosts))
            _assert_workspace(secondary_api.patch_workspace(foreign_id, host_ids=foreign_members), shared_name, 3)
            _assert_workspace(
                secondary_api.patch_workspace(foreign_only_id, host_ids=unassigned_foreign_hosts), foreign_only_name, 3
            )
        expected_count = len(own_hosts) if with_hosts else 0
        visible = {workspace["id"]: workspace for workspace in api.get_all_workspaces()}
        assert {own_id, own_only_id} <= visible.keys()
        assert {foreign_id, foreign_only_id}.isdisjoint(visible)
        assert visible[own_id]["host_count"] == expected_count
        assert api.get_workspace_list(name=foreign_only_name) == []
        (matched,) = _assert_workspace_ids(api.get_workspace_list(name=shared_name), [own_id])
        assert matched["host_count"] == expected_count

    renamed = api.patch_workspace(own_id, name=foreign_only_name)
    _assert_workspace(renamed, foreign_only_name, len(own_hosts))
    assert renamed["id"] == own_id
    api.wait_for_workspace(own_id, foreign_only_name, host_ids=own_hosts)
    secondary_api.wait_for_workspace(foreign_only_id, foreign_only_name, host_ids=unassigned_foreign_hosts)

    secondary_api.remove_hosts_from_workspace(foreign_only_id, unassigned_foreign_hosts)
    secondary_api.wait_for_workspace(foreign_only_id, foreign_only_name, host_ids=[])
    for added_hosts in (foreign_members, unassigned_foreign_hosts):
        response = api.add_hosts_to_workspace_response(foreign_id, added_hosts)
        assert response.status_code == 404, response.text

    _assert_unassigned_hosts(api, unassigned_host_ids)
    response = api.add_hosts_to_workspace_response(foreign_id, unassigned_host_ids)
    assert response.status_code == 404, response.text
    _assert_unassigned_hosts(api, unassigned_host_ids)

    response = api.patch_workspace_response(foreign_id, {"name": f"{workspace_prefix}renamed", "host_ids": own_hosts})
    assert response.status_code == 404, response.text
    response = api.delete_workspaces_response([foreign_id])
    assert response.status_code == 404, response.text

    response = api.add_hosts_to_workspace_response(own_id, unassigned_foreign_hosts)
    assert response.status_code == 400, response.text
    assert "Could not find existing host(s) with ID" in response.text
    assert all(host_id in response.text for host_id in unassigned_foreign_hosts)
    response = api.patch_workspace_response(own_id, {"host_ids": unassigned_foreign_hosts})
    assert response.status_code == 400, response.text
    assert "Could not find existing host(s) with ID" in response.text
    assert all(host_id in response.text for host_id in unassigned_foreign_hosts)

    invalid_name = f"{workspace_prefix}invalid"
    response = api.create_workspace_response({"name": invalid_name, "host_ids": [foreign_members[0]]})
    assert response.status_code == 400, response.text
    assert f"Could not find existing host(s) with ID {{'{foreign_members[0]}'}}." in response.json()["detail"]
    assert api.get_workspace_list(name=invalid_name) == []
    assert api.get_host_list(workspace_name=[invalid_name]) == []

    for workspace_id in (own_only_id, foreign_id):
        response = api.remove_hosts_from_workspace_response(workspace_id, foreign_members)
        assert response.status_code == 404, response.text
    response = api.remove_hosts_from_workspaces_response([foreign_members[0]])
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "One or more hosts not found."
    response = api.remove_hosts_from_workspaces_response([own_hosts[0], foreign_members[0]])
    assert response.status_code == 404, response.text

    api.wait_for_workspace(own_id, foreign_only_name, host_ids=own_hosts)
    api.wait_for_workspace(own_only_id, own_only["name"], host_ids=[])
    secondary_api.wait_for_workspace(foreign_id, shared_name, host_ids=foreign_members)
    _assert_workspace_ids(secondary_api.get_workspace_list(name=workspace_prefix), [foreign_id, foreign_only_id])
    _assert_unassigned_hosts(secondary_api, unassigned_foreign_hosts)
