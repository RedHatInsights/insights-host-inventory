from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from time import monotonic
from time import sleep
from typing import Any
from uuid import UUID

import pytest

from integration_tests.utils.rest_api import InventoryAPI
from integration_tests.utils.user import TestUser

DEFAULT_SETTINGS = {
    "conventional_time_to_stale": 104_400,
    "conventional_time_to_stale_warning": 604_800,
    "conventional_time_to_delete": 2_592_000,
}
# https://redhat.atlassian.net/browse/RHINENG-20674
CUSTOM_SETTINGS = {field: seconds + 4_000 for field, seconds in DEFAULT_SETTINGS.items()}
UPDATED_SETTINGS = {field: seconds + 8_000 for field, seconds in DEFAULT_SETTINGS.items()}


@pytest.fixture(autouse=True)
def cleanup_staleness(default_user: TestUser) -> Iterator[None]:
    yield
    default_user.hbi_api.delete_staleness(missing_ok=True)


def _assert_staleness_settings(record: dict[str, Any], org_id: str, settings: dict[str, int]) -> None:
    assert record["org_id"] == org_id
    for field, seconds in settings.items():
        assert record[field] == seconds, field
        immutable_field = field.replace("conventional_", "immutable_")
        assert record[immutable_field] == seconds, immutable_field


def _assert_host_timestamps(api: InventoryAPI, host_id: str, settings: dict[str, int]) -> None:
    (host,) = api.get_hosts_by_id([host_id])
    assert host["id"] == host_id
    last_check_in = datetime.fromisoformat(host["last_check_in"])
    for timestamp, field in (
        ("stale_timestamp", "conventional_time_to_stale"),
        ("stale_warning_timestamp", "conventional_time_to_stale_warning"),
        ("culled_timestamp", "conventional_time_to_delete"),
    ):
        assert datetime.fromisoformat(host[timestamp]) == last_check_in + timedelta(seconds=settings[field]), timestamp


def test_staleness_settings_lifecycle(default_user: TestUser) -> None:
    api = default_user.hbi_api
    response = api.get_default_staleness_response()
    assert response.status_code == 200, response.text
    defaults = response.json()
    assert defaults["id"] == "system_default"
    assert defaults["created"] is None
    assert defaults["updated"] is None
    _assert_staleness_settings(defaults, default_user.org_id, DEFAULT_SETTINGS)
    response = api.get_staleness_response()
    assert response.status_code == 200, response.text
    assert response.json() == defaults

    (host,) = default_user.uploader.create_hosts(1)
    host_id = host["id"]
    _assert_host_timestamps(api, host_id, DEFAULT_SETTINGS)

    response = api.create_staleness_response(CUSTOM_SETTINGS)
    assert response.status_code == 201, response.text
    created = response.json()
    assert str(UUID(created["id"])) == created["id"]
    assert datetime.fromisoformat(created["created"]) <= datetime.fromisoformat(created["updated"])
    _assert_staleness_settings(created, default_user.org_id, CUSTOM_SETTINGS)
    response = api.get_staleness_response()
    assert response.status_code == 200, response.text
    assert response.json() == created
    _assert_host_timestamps(api, host_id, CUSTOM_SETTINGS)

    response = api.patch_staleness_response(UPDATED_SETTINGS)
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["id"] == created["id"]
    assert updated["created"] == created["created"]
    assert datetime.fromisoformat(updated["updated"]) > datetime.fromisoformat(created["updated"])
    _assert_staleness_settings(updated, default_user.org_id, UPDATED_SETTINGS)
    response = api.get_staleness_response()
    assert response.status_code == 200, response.text
    assert response.json() == updated
    _assert_host_timestamps(api, host_id, UPDATED_SETTINGS)

    response = api.delete_staleness_response()
    assert response.status_code == 204, response.text
    assert not response.content
    response = api.get_staleness_response()
    assert response.status_code == 200, response.text
    assert response.json() == defaults
    _assert_host_timestamps(api, host_id, DEFAULT_SETTINGS)


def test_staleness_settings_are_isolated_between_accounts(
    default_user: TestUser, secondary_user: TestUser | None
) -> None:
    assert secondary_user is not None, "Configure secondary_user for account isolation tests"
    api = default_user.hbi_api
    secondary_api = secondary_user.hbi_api
    defaults = api.get_staleness()
    assert defaults["id"] == "system_default"
    secondary = secondary_api.get_staleness()

    created = api.create_staleness(CUSTOM_SETTINGS)
    assert created["id"] != "system_default"
    _assert_staleness_settings(created, default_user.org_id, CUSTOM_SETTINGS)
    assert api.get_staleness() == created
    assert secondary_api.get_staleness() == secondary

    updated = api.patch_staleness(UPDATED_SETTINGS)
    assert updated["id"] == created["id"]
    _assert_staleness_settings(updated, default_user.org_id, UPDATED_SETTINGS)
    assert api.get_staleness() == updated
    assert secondary_api.get_staleness() == secondary

    api.delete_staleness()
    assert api.get_staleness() == defaults
    assert secondary_api.get_staleness() == secondary


# https://issues.redhat.com/browse/ESSNTL-1382
# https://issues.redhat.com/browse/RHINENG-20318
def test_host_staleness_lifecycle(default_user: TestUser) -> None:
    api = default_user.hbi_api
    assert api.get_staleness()["id"] == "system_default"
    # The reaper can delete any host in the organization while this short policy is active.
    # Run in an exclusive test organization containing only disposable hosts.
    settings = {
        "conventional_time_to_stale": 30,
        "conventional_time_to_stale_warning": 50,
        "conventional_time_to_delete": 70,
    }
    api.create_staleness(settings)
    insights_id = default_user.uploader.create_host(wait_for_created=False).insights_id

    host_id: str | None = None
    last_check_in: datetime | None = None
    for state, age in (
        ("fresh", 0),
        ("stale", settings["conventional_time_to_stale"]),
        ("stale_warning", settings["conventional_time_to_stale_warning"]),
        ("culled", settings["conventional_time_to_delete"]),
    ):
        if last_check_in is not None:
            transition = last_check_in + timedelta(seconds=age)
            now = datetime.now(UTC)
            delay = (transition - now).total_seconds()
            assert delay <= age + 10, f"Host check-in {last_check_in} is ahead of the test clock {now}"
            sleep(max(0, delay))

        visible = state != "culled"
        staleness = [state] if visible else None
        deadline = monotonic() + (60 if state == "fresh" else 10)
        while True:
            results = api.get_host_list(insights_id=insights_id, staleness=staleness)
            if bool(results) == visible:
                break
            assert monotonic() < deadline, f"Host {insights_id} did not reach {state}"
            sleep(1)

        if state == "fresh":
            (host,) = results
            host_id = host["id"]
            last_check_in = datetime.fromisoformat(host["last_check_in"])
        expected = [host_id] if visible else []
        assert [result["id"] for result in results] == expected, state

        for staleness_filter in ("fresh", "stale", "stale_warning"):
            if staleness_filter != state:
                assert api.get_host_list(insights_id=insights_id, staleness=[staleness_filter]) == [], (
                    state,
                    staleness_filter,
                )

        if visible:
            assert [result["id"] for result in api.get_host_list(insights_id=insights_id)] == expected, state

    assert api.get_host_list(insights_id=insights_id, staleness=["unknown"]) == []
    assert host_id is not None
    response = api.get_hosts_by_id_response([host_id])
    assert response.status_code == 404, response.text
