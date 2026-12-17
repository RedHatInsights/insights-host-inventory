from datetime import UTC
from datetime import datetime
from time import monotonic
from time import sleep

import pytest
from iqe_library.email import create_gmail_client

from integration_tests.utils.app import TestApp


def test_new_system_registered_email(test_app: TestApp) -> None:
    notifications = test_app.notifications
    endpoint_id = notifications.get_or_create_email_endpoint()
    with (
        create_gmail_client(test_app.config.gmail_token) as gmail,
        notifications.setup_behavior_group(
            bundle="rhel",
            application="inventory",
            event_type="new-system-registered",
            endpoint_ids=[endpoint_id],
        ),
    ):
        start = datetime.now(UTC)
        host_data = test_app.uploader.create_host(wait_for_created=False)
        try:
            test_app.uploader.wait_for_host_created(host_data.insights_id)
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
            for host in test_app.hbi_api.get_host_list(insights_id=host_data.insights_id):
                test_app.api_session.delete(f"{test_app.hbi_api.base_url}/hosts/{host['id']}").raise_for_status()
