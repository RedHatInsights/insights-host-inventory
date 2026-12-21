"""Smoke test to verify the integration test setup works."""

import logging

import pytest

from integration_tests.utils.user import TestUser

logger = logging.getLogger(__name__)


def test_hosts_status_code(default_user: TestUser, request: pytest.FixtureRequest) -> None:
    response = default_user.hbi_api.get_host_list_response()
    assert response.status_code == 200

    # Only Stage also exercises certificate authentication.
    if default_user.config.current_env.lower() == "stage":
        default_user_cert: TestUser = request.getfixturevalue("default_user_cert")
        response = default_user_cert.hbi_api.get_host_list_response()
        assert response.status_code == 200
        response = default_user.hbi_api.get_host_list_response()
        assert response.status_code == 200


def test_create_host(default_user: TestUser) -> None:
    host_data = default_user.uploader.create_host()
    assert host_data.insights_id == host_data.subscription_manager_id
    response_hosts = default_user.hbi_api.get_host_list(fqdn=host_data.fqdn)
    assert len(response_hosts) == 1
    assert response_hosts[0]["insights_id"] == host_data.insights_id
    assert response_hosts[0]["subscription_manager_id"] == host_data.subscription_manager_id
