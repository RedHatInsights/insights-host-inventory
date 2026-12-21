import os
import re
from collections.abc import Generator
from collections.abc import Iterator
from itertools import batched
from pathlib import Path

import pytest
from dynaconf.base import Settings
from iqe_library.config import load_config
from pytest import Config as PytestConfig

from integration_tests import TEST_RESOURCE_PREFIX
from integration_tests.utils.rest_api import MAX_PAGE_SIZE
from integration_tests.utils.user import TestUser
from integration_tests.utils.user import build_test_user

_LOG_FORMAT = "%(levelname)s %(asctime)s %(message)s"
_LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_ANSI_COLOR = re.compile(r"\x1b\[[0-9;]*m")


def pytest_configure(config: PytestConfig) -> None:
    config.option.log_cli_level = "INFO"
    config.option.log_cli_format = _LOG_FORMAT
    config.option.log_cli_date_format = _LOG_DATE_FORMAT
    config.option.log_format = config.getoption("log_format", default=None) or _LOG_FORMAT
    config.option.log_date_format = config.getoption("log_date_format", default=None) or _LOG_DATE_FORMAT


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    # The teardown report includes captured logs from setup, call, and teardown.
    if report.when != "teardown":
        return report

    ibutsu = item.config.pluginmanager.get_plugin("ibutsu")
    if ibutsu is None or not item.config.stash[ibutsu.ibutsu_plugin_key].enabled:
        return report

    logs = _ANSI_COLOR.sub("", report.caplog)
    if logs:
        result = item.stash[ibutsu.ibutsu_result_key]
        result.attach_artifact("pytest.log", logs.encode("utf-8", errors="backslashreplace"))

    return report


@pytest.fixture(scope="session")
def config() -> Settings:
    config_path = Path(os.environ.get("HBI_TEST_CONFIG_PATH", Path(__file__).parents[1] / "config.yaml"))
    return load_config(config_path)


@pytest.fixture(scope="session", autouse=True)
def ephemeral_users(default_user: TestUser) -> Iterator[None]:
    config = default_user.config
    if config.current_env.lower() == "ephemeral":
        from iqe_library.users import provision_users_from_config

        from integration_tests.utils.rbac import setup_configured_rbac

        provision_users_from_config(config)
        if any("rbac" in user for user in config.users.values()):
            with setup_configured_rbac(default_user):
                yield
            return
    yield


def _delete_test_resources(user: TestUser) -> None:
    api = user.hbi_api
    api.delete_hosts(hostname_or_id=TEST_RESOURCE_PREFIX)
    workspace_ids = [
        workspace["id"]
        for workspace in api.get_all_workspaces(name=TEST_RESOURCE_PREFIX)
        if workspace["name"].casefold().startswith(TEST_RESOURCE_PREFIX)
    ]
    for batch in batched(workspace_ids, MAX_PAGE_SIZE, strict=False):
        api.delete_workspaces(list(batch))


@pytest.fixture(scope="session", autouse=True)
def cleanup_test_resources(default_user: TestUser, secondary_user: TestUser | None) -> Iterator[None]:
    """Reset default-user staleness and delete matching hosts and workspaces."""
    yield
    default_user.hbi_api.delete_staleness(missing_ok=True)
    _delete_test_resources(default_user)
    if secondary_user is not None:
        _delete_test_resources(secondary_user)


@pytest.fixture(scope="session")
def default_user(config: Settings) -> Iterator[TestUser]:
    with build_test_user(config) as test_user:
        yield test_user


@pytest.fixture(scope="session")
def secondary_user(default_user: TestUser) -> Iterator[TestUser | None]:
    config = default_user.config
    if username := config.get("secondary_user"):
        with build_test_user(config, user=username) as test_user:
            assert test_user.org_id != default_user.org_id
            yield test_user
    else:
        yield None


@pytest.fixture(scope="session")
def default_user_cert(config: Settings) -> Iterator[TestUser]:
    if config.current_env.lower() == "ephemeral":
        pytest.skip("Certificate authentication requires Stage or Prod")
    with build_test_user(config, auth_type="cert") as test_user:
        yield test_user
