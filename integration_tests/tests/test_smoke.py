"""Smoke test to verify the integration test setup works."""

import logging

from integration_tests.utils.user import TestUser
from integration_tests.utils.user import build_test_user

logger = logging.getLogger(__name__)


def test_hosts_status_code(default_test_user: TestUser) -> None:
    # Only Stage also exercises certificate authentication.
    if default_test_user.config.current_env.lower() != "stage":
        response = default_test_user.hbi_api.get_host_list_response()
        assert response.status_code == 200
        return

    with build_test_user(default_test_user.config, auth_type="cert") as cert_user:
        response = default_test_user.hbi_api.get_host_list_response()
        assert response.status_code == 200
        response = cert_user.hbi_api.get_host_list_response()
        assert response.status_code == 200
        response = default_test_user.hbi_api.get_host_list_response()
        assert response.status_code == 200


def test_create_host(default_test_user: TestUser) -> None:
    host_data = default_test_user.uploader.create_host()
    assert host_data.insights_id == host_data.subscription_manager_id
    response_hosts = default_test_user.hbi_api.get_host_list(fqdn=host_data.fqdn)
    assert len(response_hosts) == 1
    assert response_hosts[0]["insights_id"] == host_data.insights_id
    assert response_hosts[0]["subscription_manager_id"] == host_data.subscription_manager_id
