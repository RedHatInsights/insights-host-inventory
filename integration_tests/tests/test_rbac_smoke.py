from integration_tests.utils.app import TestApp


def test_rbac_user_setup(test_app: TestApp) -> None:
    from iqe_library.rbac.v2 import RbacV2Client

    config = test_app.config
    user = config.non_org_admin_user
    username = config.users[user].auth.basic.username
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
