from collections.abc import Callable
from collections.abc import Iterator
from contextlib import AbstractContextManager
from contextlib import ExitStack
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import Literal
from typing import NotRequired
from typing import TypedDict

import yaml
from iqe_library.rbac.v1 import RbacV1Client
from iqe_library.rbac.v2 import RbacV2Client
from iqe_library.rbac.v2 import WorkspaceGrant

from integration_tests.utils.user import TestUser

_PROFILES_PATH = Path(__file__).parents[2] / "scripts/rbac-setup/vars/users.yml"
type _WorkspaceType = Literal["root", "default", "ungrouped-hosts"]


class _Role(TypedDict):
    type: Literal["preconfigured", "custom"]
    workspace_type: _WorkspaceType
    role_name: NotRequired[str]
    role_name_v2: NotRequired[str]
    permission: NotRequired[str]


def _workspace_grant(
    role: _Role, role_id: Callable[[str], str], workspace_id: Callable[[_WorkspaceType], str]
) -> WorkspaceGrant:
    workspaces = [workspace_id(role["workspace_type"])]
    if role["type"] == "custom":
        return WorkspaceGrant(workspaces, permissions=[role["permission"]])
    return WorkspaceGrant(workspaces, role_ids=[role_id(role.get("role_name_v2", role["role_name"]))])


@contextmanager
def setup_configured_rbac(test_user: TestUser) -> Iterator[None]:
    """Apply the configured profiles to the ephemeral test organization for the session."""
    with _PROFILES_PATH.open(encoding="utf-8") as stream:
        profiles: dict[str, list[_Role]] = {user["suffix"]: user["roles"] for user in yaml.safe_load(stream)["users"]}

    users: dict[str, list[_Role]] = {}
    for name, user in test_user.config.users.items():
        if "rbac" not in user:
            continue
        if str(user.attributes.org_id) != test_user.org_id or user.attributes.get("is_org_admin", False):
            raise ValueError(f"RBAC user {name!r} must be a non-admin in the test administrator's organization")
        profile = user.rbac
        if not isinstance(profile, str) or profile not in profiles:
            raise ValueError(f"Unknown RBAC profile {profile!r} for user {name!r}")
        username = user.attributes.username
        if username in users:
            raise ValueError(f"Duplicate RBAC username {username!r}")
        users[username] = profiles[profile]

    rbac = test_user.rbac
    role_id = cache(rbac.get_role_id)
    workspace_id = cache(rbac.get_workspace_id) if isinstance(rbac, RbacV2Client) else None
    setups: dict[str, AbstractContextManager[str]] = {}
    for username, roles in users.items():
        if not roles:
            continue
        if isinstance(rbac, RbacV1Client):
            setups[username] = rbac.setup_user(
                username,
                [role["permission"] for role in roles if role["type"] == "custom"],
                role_ids=[role_id(role["role_name"]) for role in roles if role["type"] == "preconfigured"],
            )
        else:
            assert workspace_id is not None
            setups[username] = rbac.setup_user_with_grants(
                username, [_workspace_grant(role, role_id, workspace_id) for role in roles]
            )

    rbac.clear_default_access()
    with ExitStack() as groups:
        for username in users:
            rbac.reset_user_groups(username)
            if username in setups:
                groups.enter_context(setups[username])
        yield
