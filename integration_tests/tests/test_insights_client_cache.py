from iqe_library.archive import HostArchiveData

from integration_tests import TEST_RESOURCE_PREFIX
from integration_tests.utils.user import TestUser


def test_cache_invalidation_insights_client_get_hosts_list_create_host(
    default_user_cert: TestUser, default_user: TestUser
) -> None:
    host = HostArchiveData.random(TEST_RESOURCE_PREFIX)
    api = default_user_cert.hbi_api
    assert api.get_host_list(insights_id=host.insights_id) == []

    default_user_cert.uploader.create_host(host, wait_for_created=False)
    # Use the default session for readiness so the next certificate request checks the cache directly.
    created = default_user.uploader.wait_for_host_created(host.insights_id)
    assert [result["id"] for result in api.get_host_list(insights_id=host.insights_id)] == [created["id"]]


def test_cache_invalidation_insights_client_get_hosts_list_delete_host_by_id(
    default_user_cert: TestUser, default_user: TestUser
) -> None:
    host = default_user_cert.uploader.create_host(wait_for_created=False)
    # Certificate auth can see the host before it is available to the default user.
    created = default_user.uploader.wait_for_host_created(host.insights_id)
    api = default_user_cert.hbi_api
    assert [result["id"] for result in api.get_host_list(insights_id=host.insights_id)] == [created["id"]]

    default_user.hbi_api.delete_hosts_by_id([created["id"]], wait_for_deleted=False)
    assert api.get_host_list(insights_id=host.insights_id) == []
