import pytest
from dynaconf.base import Settings
from iqe_library.ephemeral import EphemeralEnvParser

from integration_tests.utils.oc_jobs import run_cronjob


def test_host_reaper_completes(config: Settings) -> None:
    if config.current_env.lower() != "ephemeral":
        pytest.skip("The host reaper smoke test requires an ephemeral environment")

    namespace = EphemeralEnvParser(config.ephemeral.namespace).namespace
    run_cronjob("host-inventory-reaper", namespace=namespace)
