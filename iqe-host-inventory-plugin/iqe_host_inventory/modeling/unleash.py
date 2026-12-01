import logging
from functools import cached_property
from time import sleep

import attr
import pytest
from iqe.base.feature_flags import get_feature_flag_backend
from iqe.base.feature_flags.consoledot_proxy import ConsoleDotProxyBackend
from iqe.base.feature_flags.unleash import UnleashBackend
from iqe.base.feature_flags.unleash import UnleashFlagRequest
from iqe.base.feature_flags.unleash import _RequestType
from iqe.base.modeling import BaseEntity

from iqe_host_inventory.utils import get_org_id

logger = logging.getLogger(__name__)


class UnavailableUnleashBackend:
    """Stand-in for ephemeral environments that don't have an Unleash server.

    Mirrors HBI's behavior when it can't reach Unleash: every flag has its fallback value
    (disabled).
    """

    def has_flag(self, feature_name: str, *args, **kwargs) -> bool:
        return False

    def is_enabled(self, feature_name: str, *args, **kwargs) -> bool:
        return False


def _is_unleash_server_configured(application) -> bool:
    """Check whether the environment provides a usable Unleash server (Clowder `featureFlags`)."""
    config = application.config.FEATURE_FLAGS.get("backends", {}).get("unleash", {})
    # Unrendered values can be either None or the string "None"
    return all(config.get(key) not in (None, "", "None") for key in ("hostname", "port"))


@attr.s
class HBIUnleash(BaseEntity):
    @cached_property
    def _unleash(self) -> UnleashBackend | ConsoleDotProxyBackend | UnavailableUnleashBackend:
        if self.application.config.current_env in ["ephemeral", "clowder_smoke"]:
            if _is_unleash_server_configured(self.application):
                unleash = get_feature_flag_backend("unleash", self.application)
            else:
                logger.warning(
                    "Unleash server is not available in this environment, "
                    "all feature flags will use their fallback values (disabled)"
                )
                unleash = UnavailableUnleashBackend()
        else:
            unleash = self.application.feature_flag

        return unleash

    def toggle_feature_flag(self, flag: str, enable: bool = True):
        """Help function to toggle feature flag.

        Toggling a feature flag is possible only in ephemeral environments with an Unleash server.
        In the stage/prod environment (or an ephemeral environment without Unleash),
        this function checks the value of the flag.
        If it is different from the `enable` parameter, it skips the test.

        """
        if isinstance(self._unleash, UnavailableUnleashBackend):
            if enable:
                pytest.skip(f"Can't enable '{flag}' feature flag: Unleash is not available.")
            logger.info(f"'{flag}' feature flag already set to: {enable}.")
        elif isinstance(self._unleash, UnleashBackend):
            logger.info(f"Switching '{flag}' feature flag to: {enable}")
            if enable:
                self._unleash.admin.enable_flag(flag)
            else:
                self._unleash.admin.disable_flag(flag)
            sleep(1.5)  # HBI Unleash cache gets refreshed every second in ephemeral
        elif isinstance(self._unleash, ConsoleDotProxyBackend):
            if enable == self._unleash.is_enabled(flag):
                logger.info(f"'{flag}' feature flag already set to: {enable}.")
            else:
                pytest.skip(
                    f"'{flag}' feature flag is set to {not enable} in current environment."
                )

    @cached_property
    def kessel_force_single_checks_flag(self) -> str:
        feature_flag = "hbi.api.kessel-force-single-checks-for-bulk"

        if isinstance(self._unleash, UnleashBackend) and not self._unleash.has_flag(feature_flag):
            flag_request = UnleashFlagRequest(
                name=feature_flag,
                description="Force single Kessel checks for bulk endpoints",
                type=_RequestType.RELEASE,
                impressionData=False,
            )
            self._unleash.admin.create_flag(flag_request=flag_request)

        return feature_flag

    @cached_property
    def rbac_workspaces_flag(self) -> str:
        feature_flag = "platform.rbac.workspaces"

        if isinstance(self._unleash, UnleashBackend) and not self._unleash.has_flag(feature_flag):
            flag_request = UnleashFlagRequest(
                name=feature_flag,
                description="RBAC v2 toggle",
                type=_RequestType.RELEASE,
                impressionData=False,
            )
            self._unleash.admin.create_flag(flag_request=flag_request)

        return feature_flag

    @cached_property
    def rbac_workspace_access_check_v2_flag(self) -> str:
        feature_flag = "rbac.workspace-access-check-v2.enabled"

        if isinstance(self._unleash, UnleashBackend) and not self._unleash.has_flag(feature_flag):
            flag_request = UnleashFlagRequest(
                name=feature_flag,
                description="RBAC workspaces v2 access checks toggle",
                type=_RequestType.RELEASE,
                impressionData=False,
            )
            self._unleash.admin.create_flag(flag_request=flag_request)

        return feature_flag

    @cached_property
    def hbi_rbac_v2_flag(self) -> str:
        feature_flag = "hbi.rbac-v2"

        if isinstance(self._unleash, UnleashBackend) and not self._unleash.has_flag(feature_flag):
            flag_request = UnleashFlagRequest(
                name=feature_flag,
                description="HBI RBAC v2 authz checks toggle",
                type=_RequestType.RELEASE,
                impressionData=False,
            )
            self._unleash.admin.create_flag(flag_request=flag_request)

        return feature_flag

    @cached_property
    def inventory_views_rbac_flag(self) -> str:
        feature_flag = "hbi.inventory-views-rbac"

        if isinstance(self._unleash, UnleashBackend) and not self._unleash.has_flag(feature_flag):
            flag_request = UnleashFlagRequest(
                name=feature_flag,
                description="Per-service RBAC for host views app_data",
                type=_RequestType.RELEASE,
                impressionData=False,
            )
            self._unleash.admin.create_flag(flag_request=flag_request)

        return feature_flag

    def is_flag_enabled(self, flag: str) -> bool:
        return self._unleash.is_enabled(flag, context={"orgId": get_org_id(self.application)})

    @cached_property
    def is_rbac_workspaces_enabled(self) -> bool:
        return self.is_flag_enabled(self.rbac_workspaces_flag)

    @cached_property
    def is_hbi_rbac_v2_enabled(self) -> bool:
        return self.is_flag_enabled(self.hbi_rbac_v2_flag)
