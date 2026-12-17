from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from functools import cached_property
from typing import TYPE_CHECKING

from dynaconf.base import Settings
from iqe_library.http import create_session_from_config
from iqe_library.notifications import NotificationsClient
from iqe_library.unleash import ConsoleDotFlags
from iqe_library.unleash import EphemeralUnleash
from requests import Session

if TYPE_CHECKING:
    from iqe_library.rbac.v1 import RbacV1Client
    from iqe_library.rbac.v2 import RbacV2Client

    from integration_tests.utils.archive import ArchiveUploader
    from integration_tests.utils.rest_api import InventoryAPI


@dataclass
class TestApp:
    __test__ = False  # Otherwise pytest would think that this class includes tests
    config: Settings
    api_session: Session
    base_url: str
    user: str | None = None
    uploader: ArchiveUploader = field(init=False)
    hbi_api: InventoryAPI = field(init=False)

    def __post_init__(self) -> None:
        from integration_tests.utils.archive import ArchiveUploader
        from integration_tests.utils.rest_api import InventoryAPI

        self.uploader = ArchiveUploader(test_app=self)
        self.hbi_api = InventoryAPI(test_app=self)

    @property
    def org_id(self) -> str:
        user = self.user if self.user is not None else self.config.default_user
        return str(self.config.users[user].attributes.org_id)

    @cached_property
    def notifications(self) -> NotificationsClient:
        return NotificationsClient(self.base_url, self.api_session, timeout=self.config.http.get("timeout", 30))

    @cached_property
    def unleash(self) -> ConsoleDotFlags | EphemeralUnleash:
        """Use local Unleash or the app's user-authenticated ConsoleDot session."""
        if self.config.current_env.lower() == "ephemeral":
            return EphemeralUnleash(self.config.ephemeral.namespace)
        return ConsoleDotFlags(self.base_url, self.api_session)

    @property
    def rbac(self) -> RbacV1Client | RbacV2Client:
        """Use the account's RBAC write API without changing its opt-in state."""
        flag = self.unleash.get_flag("platform.rbac.workspaces", org_id=self.org_id)
        rbac_url = f"{self.base_url.rstrip('/')}/api/rbac"
        response = self.api_session.get(f"{rbac_url}/v1/tenant/opt-in/")
        response.raise_for_status()
        v2_opted_in = response.json()["v2_opted_in"]
        if not isinstance(v2_opted_in, bool):
            raise RuntimeError("RBAC returned an invalid v2 opt-in state")
        # The flag and the tenant's write API can change independently.
        if flag is not None and flag.enabled != v2_opted_in:
            raise RuntimeError("platform.rbac.workspaces disagrees with the RBAC tenant's v2 opt-in state")
        if v2_opted_in:
            from iqe_library.rbac.v2 import RbacV2Client

            return RbacV2Client(rbac_url, self.api_session)

        from iqe_library.rbac.v1 import RbacV1Client

        return RbacV1Client(rbac_url, self.api_session)


@contextmanager
def create_test_app(config: Settings, *, user: str | None = None, auth_type: str | None = None) -> Iterator[TestApp]:
    """Own one independent session for the lifetime of an app, without changing config."""
    if auth_type is None:
        auth_type = config.http.default_auth_type
    base_url = config.cert_base_url if auth_type == "cert" else config.base_url
    with create_session_from_config(config, user=user, auth_type=auth_type) as session:
        yield TestApp(config=config, api_session=session, base_url=base_url, user=user)
