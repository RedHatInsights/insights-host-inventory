import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from time import monotonic
from time import sleep
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from dynaconf.base import Settings
from iqe_library.archive import HostArchiveData
from iqe_library.email import GmailClient
from iqe_library.email import create_gmail_client

from integration_tests.utils.archive import TEST_HOST_FQDN_PREFIX
from integration_tests.utils.email import wait_for_email
from integration_tests.utils.user import TestUser

# Remove this skip once Notifications is deployed alongside Inventory in ephemeral.
pytestmark = pytest.mark.skipif(
    os.getenv("ENV_FOR_DYNACONF", "stage").lower() == "ephemeral",
    reason="The HBI ephemeral deployment does not include Notifications yet",
)

EVENT_NAMES = {
    "new-system-registered": "New system registered",
    "system-deleted": "System deleted",
}
BUNDLE_NAME = "Red Hat Enterprise Linux"
DIGEST_SUBJECT = f"Daily Digest - {BUNDLE_NAME}"
TAGS = [
    {"namespace": "insights-client", "key": "suite", "value": "inventory"},
    {"namespace": "hbi-test", "key": "case", "value": "notifications"},
]


@pytest.fixture(scope="module")
def gmail_client(config: Settings) -> Iterator[GmailClient | None]:
    if config.current_env.lower() == "ephemeral":
        yield None
        return
    with create_gmail_client(config.gmail_token) as client:
        yield client


@pytest.fixture(scope="module")
def email_endpoint(default_user: TestUser) -> str | None:
    if default_user.config.current_env.lower() == "ephemeral":
        return None
    return default_user.notifications.get_or_create_email_endpoint()


@pytest.fixture(scope="module")
def registration_notifications(default_user: TestUser, email_endpoint: str | None) -> Iterator[None]:
    if email_endpoint is None:
        yield
        return
    with default_user.notifications.setup_behavior_group(
        bundle="rhel", application="inventory", event_type="new-system-registered", endpoint_ids=[email_endpoint]
    ):
        yield


@pytest.fixture(scope="module")
def deletion_notifications(default_user: TestUser, email_endpoint: str | None) -> Iterator[None]:
    if email_endpoint is None:
        yield
        return
    with default_user.notifications.setup_behavior_group(
        bundle="rhel", application="inventory", event_type="system-deleted", endpoint_ids=[email_endpoint]
    ):
        yield


@contextmanager
def _tagged_host(upload_user: TestUser, default_user: TestUser) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    data = HostArchiveData.random(
        fqdn_prefix=TEST_HOST_FQDN_PREFIX,
        insights_id=str(uuid4()),
        subscription_manager_id=str(uuid4()),
        tags=TAGS,
    )
    try:
        upload_user.uploader.create_host(data, wait_for_created=False)
        # Certificate auth bypasses Kessel; wait for visibility to the default user.
        host = default_user.uploader.wait_for_host_created(data.insights_id)
        assert host["subscription_manager_id"] == data.subscription_manager_id
        (profile,) = upload_user.hbi_api.get_hosts_system_profile(
            [host["id"]], fields={"system_profile": ["operating_system"]}
        )
        yield host, profile["system_profile"]
    finally:
        default_user.hbi_api.delete_hosts(insights_id=data.insights_id)


def _assert_event_payload(
    notification: dict[str, Any],
    event_type: str,
    host: dict[str, Any],
    system_profile: dict[str, Any],
    host_url: str | None,
) -> None:
    assert notification.keys() == {"org_id", "application", "bundle", "context", "events", "event_type", "timestamp"}
    assert notification["org_id"] == host["org_id"]
    assert notification["application"] == "inventory"
    assert notification["bundle"] == "rhel"
    assert notification["event_type"] == event_type
    datetime.fromisoformat(notification["timestamp"])

    operating_system = system_profile.get("operating_system")
    rhel_version = ""
    if operating_system and operating_system["name"].lower() == "rhel":
        rhel_version = f"{operating_system['major']}.{operating_system['minor']}"
    context = {
        "inventory_id": host["id"],
        "hostname": host.get("fqdn") or "",
        "display_name": host["display_name"],
        "rhel_version": rhel_version,
        "tags": {tag["namespace"]: {tag["key"]: [tag["value"]]} for tag in TAGS},
    }

    (event,) = notification["events"]
    groups = event["payload"]["groups"]
    assert isinstance(groups, list)
    assert len(groups) <= 1
    payload = {
        "insights_id": host.get("insights_id") or "",
        "subscription_manager_id": host.get("subscription_manager_id") or "",
        "satellite_id": host.get("satellite_id") or "",
        "groups": groups,
    }
    if event_type == "new-system-registered":
        if host_url is None:
            # The ephemeral gateway and HBI's configured ConsoleDot hostname can differ.
            host_url = notification["context"]["host_url"]
            assert urlsplit(host_url).path == f"/insights/inventory/{host['id']}"
        context["host_url"] = host_url
        payload["reporter"] = host["reporter"]
        payload["system_check_in"] = host["created"]
    assert notification["context"] == context
    assert event == {"metadata": {}, "payload": payload}


def _assert_instant_notification(
    default_user: TestUser,
    gmail_client: GmailClient | None,
    event_type: str,
    host: dict[str, Any],
    system_profile: dict[str, Any],
    start: datetime,
) -> None:
    event_name = EVENT_NAMES[event_type]
    display_name = host["display_name"]
    notification_url = None
    if gmail_client is not None:
        inventory_url = f"{default_user.base_url}/insights/inventory/"
        notification_url = inventory_url + host["id"] if event_type == "new-system-registered" else inventory_url
        # Gmail can round the receipt time down to the start of the trigger second.
        email = wait_for_email(
            gmail_client,
            subject_contains=f"Instant notification - {event_name} - Inventory - {BUNDLE_NAME}",
            body_contains=display_name,
            start_time=start.replace(microsecond=0),
        )
        assert f"Inventory - {BUNDLE_NAME}" in email.body
        assert event_name in email.body
        assert notification_url in email.body

    deadline = monotonic() + 60
    while monotonic() < deadline:
        entries = default_user.notifications.get_events(
            event_type_display_name=event_name,
            include_actions=gmail_client is not None,
            include_payload=True,
            limit=100,
        )
        matching_entries = []
        for entry in entries:
            notification = json.loads(entry["payload"])
            if notification.get("context", {}).get("inventory_id") == host["id"]:
                matching_entries.append((entry, notification))
        if matching_entries:
            break
        sleep(1)
    else:
        pytest.fail(f"No {event_name!r} event logged for {display_name}")

    assert len(matching_entries) == 1, f"Expected one {event_name!r} event for {display_name}"
    (entry, notification) = matching_entries[0]
    assert entry["bundle"] == BUNDLE_NAME
    assert entry["application"] == "Inventory"
    assert entry["event_type"] == event_name
    if gmail_client is not None:
        assert sorted(action["endpoint_type"] for action in entry["actions"]) in (
            ["email_subscription"],
            ["drawer", "email_subscription"],
        )
        assert all(action["status"] == "SUCCESS" for action in entry["actions"])
    _assert_event_payload(notification, event_type, host, system_profile, notification_url)


@pytest.mark.usefixtures("registration_notifications")
@pytest.mark.parametrize("auth_type", ["default", "cert"])
def test_notifications_e2e_registered(
    default_user: TestUser, gmail_client: GmailClient | None, request: pytest.FixtureRequest, auth_type: str
) -> None:
    upload_user = request.getfixturevalue("default_user_cert") if auth_type == "cert" else default_user
    start = datetime.now(UTC)
    with _tagged_host(upload_user, default_user) as (host, system_profile):
        _assert_instant_notification(default_user, gmail_client, "new-system-registered", host, system_profile, start)


@pytest.mark.usefixtures("deletion_notifications")
@pytest.mark.parametrize("auth_type", ["default", "cert"])
def test_notifications_e2e_delete(
    default_user: TestUser, gmail_client: GmailClient | None, request: pytest.FixtureRequest, auth_type: str
) -> None:
    delete_user = request.getfixturevalue("default_user_cert") if auth_type == "cert" else default_user
    # Certificate upload sets the owner_id needed when deleting with certificate auth.
    with _tagged_host(delete_user, default_user) as (host, system_profile):
        start = datetime.now(UTC)
        delete_user.hbi_api.delete_hosts_by_id([host["id"]])
        _assert_instant_notification(default_user, gmail_client, "system-deleted", host, system_profile, start)


@pytest.mark.parametrize(
    ("section", "event_name"),
    [
        pytest.param("Systems deleted", "System deleted", id="deleted"),
        pytest.param("New systems registered", "New system registered", id="registered"),
    ],
)
def test_notifications_e2e_digest(
    config: Settings, gmail_client: GmailClient | None, section: str, event_name: str
) -> None:
    if gmail_client is None:
        pytest.skip("Daily digest emails require Stage or Prod")
    else:
        # Allow two hours for delivery of the midnight UTC digest.
        stage_suffix = "+stage" if config.current_env.lower() == "stage" else ""
        email = gmail_client.find_email(
            subject_contains=DIGEST_SUBJECT,
            body_contains=section,
            delivered_to=f"insights-qe+insights-inventory-qe-notifications-digest{stage_suffix}@redhat.com",
            start_time=datetime.now(UTC) - timedelta(hours=26),
        )
        assert email is not None, f"No daily digest found for {event_name!r}"
        assert DIGEST_SUBJECT in email.body
        assert event_name in email.body
        assert f"{config.base_url}/insights/inventory/" in email.body
