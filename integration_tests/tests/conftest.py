import os
import re
from collections.abc import Generator
from collections.abc import Iterator
from pathlib import Path

import pytest
from dynaconf.base import Settings
from iqe_library.config import load_config
from pytest import Config as PytestConfig
from requests import Session

from integration_tests.utils.app import TestApp
from integration_tests.utils.app import create_test_app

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
def ephemeral_users(test_app: TestApp) -> Iterator[None]:
    config = test_app.config
    if config.current_env.lower() == "ephemeral":
        from iqe_library.users import provision_users_from_config

        from integration_tests.utils.rbac import setup_configured_rbac

        provision_users_from_config(config)
        if any("rbac" in user for user in config.users.values()):
            with setup_configured_rbac(test_app):
                yield
            return
    yield


@pytest.fixture(scope="session")
def test_app(config: Settings) -> Iterator[TestApp]:
    with create_test_app(config) as app:
        yield app


@pytest.fixture(scope="session")
def api_session(test_app: TestApp) -> Session:
    return test_app.api_session
