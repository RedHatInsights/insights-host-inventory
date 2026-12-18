import logging
from time import sleep
from uuid import uuid4

import pytest
from iqe_library.unleash import EphemeralUnleash
from iqe_library.unleash import FlagValue

from integration_tests.utils.user import TestUser

logger = logging.getLogger(__name__)


def test_console_feature_flag(default_test_user: TestUser) -> None:
    if default_test_user.config.current_env.lower() not in {"stage", "prod"}:
        pytest.skip("ConsoleDot feature flags require Stage or Prod")
    name = "hbi.api.dedup-ignore-insights-id"
    flag_value = default_test_user.unleash.get_flag(name)
    logger.info("%s: %s", name, flag_value)
    assert flag_value is not None


def test_ephemeral_feature_flag(default_test_user: TestUser) -> None:
    feature_flags = default_test_user.unleash
    if not isinstance(feature_flags, EphemeralUnleash):
        pytest.skip("Unleash administration requires an ephemeral environment")
    name = f"hbi.integration-test.{uuid4().hex}"
    org_id = default_test_user.org_id
    feature_flags.create_flag(name)
    try:
        feature_flags.set_flag(name, True)
        # Unleash's client endpoint may briefly serve the prior state.
        for _ in range(20):
            if feature_flags.get_flag(name, org_id=org_id) == FlagValue(enabled=True):
                break
            sleep(0.5)
        else:
            pytest.fail(f"Unleash did not report {name!r} enabled")
    finally:
        feature_flags.set_flag(name, False)
