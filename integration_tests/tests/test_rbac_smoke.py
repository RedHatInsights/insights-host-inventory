from time import sleep

import pytest
from dynaconf.base import Settings

from integration_tests.utils.app import TestApp
from integration_tests.utils.app import create_test_app


def test_rbac_user_setup(test_app: TestApp) -> None:
    from iqe_library.rbac.v2 import RbacV2Client

    config = test_app.config
    user = config.non_org_admin_user
    username = config.users[user].attributes.username
    rbac = test_app.rbac
    permissions = ["inventory:hosts:read"]
    if isinstance(rbac, RbacV2Client):
        workspace = rbac.get_workspace_id("default")
        setup = rbac.setup_user(username, permissions, workspace_ids=[workspace])
    else:
        setup = rbac.setup_user(username, permissions)

    with setup as group_id:
        assert any(group["uuid"] == group_id for group in rbac.list_groups(username=username))
    assert not rbac.list_groups(group_id=group_id)


@pytest.mark.parametrize(
    ("user", "expected_status"),
    [
        pytest.param("insights_inventory_qe_hosts_viewer", 200, id="preconfigured-role"),
        pytest.param("insights_inventory_qe_all_read", 200, id="custom-permission"),
        pytest.param("insights_inventory_qe_no_perms", 403, id="no-grants"),
    ],
)
def test_configured_rbac_host_read_access(config: Settings, user: str, expected_status: int) -> None:
    with create_test_app(config, user=user) as app:
        # Ephemeral RBAC v2 changes may take a moment to reach Kessel.
        for _ in range(20):
            response = app.hbi_api.get_host_list_response(per_page=1)
            if response.status_code == expected_status or response.status_code not in {200, 403}:
                break
            sleep(1)
        assert response.status_code == expected_status
