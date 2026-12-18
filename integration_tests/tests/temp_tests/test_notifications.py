from datetime import UTC
from datetime import datetime
from time import monotonic
from time import sleep

import pytest
from iqe_library.email import create_gmail_client

from integration_tests.utils.user import TestUser


def test_new_system_registered_email(default_test_user: TestUser) -> None:
    if default_test_user.config.current_env.lower() == "ephemeral":
        pytest.skip("The host reaper smoke test requires an ephemeral environment")
    notifications = default_test_user.notifications
    endpoint_id = notifications.get_or_create_email_endpoint()
    with (
        create_gmail_client(default_test_user.config.gmail_token) as gmail,
        notifications.setup_behavior_group(
            bundle="rhel",
            application="inventory",
            event_type="new-system-registered",
            endpoint_ids=[endpoint_id],
        ),
    ):
        start = datetime.now(UTC)
        host_data = default_test_user.uploader.create_host(wait_for_created=False)
        try:
            default_test_user.uploader.wait_for_host_created(host_data.insights_id)
            deadline = monotonic() + 120
            while monotonic() < deadline:
                if gmail.find_email(
                    subject_contains="Instant notification - New system registered",
                    body_contains=host_data.fqdn,
                    start_time=start,
                ):
                    return
                sleep(5)
            pytest.fail(f"No registration email received for {host_data.fqdn}")
        finally:
            default_test_user.hbi_api.delete_hosts(insights_id=host_data.insights_id)
