from datetime import datetime
from time import monotonic
from time import sleep

from iqe_library.email import Email
from iqe_library.email import GmailClient


def wait_for_email(
    gmail_client: GmailClient,
    *,
    subject_contains: str,
    body_contains: str,
    start_time: datetime,
    timeout: float = 120,
) -> Email:
    """Poll Gmail once a second until a matching email arrives or the wait times out."""
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        email = gmail_client.find_email(
            subject_contains=subject_contains,
            body_contains=body_contains,
            start_time=start_time,
        )
        if email is not None:
            return email
        sleep(1)
    raise TimeoutError(f"No email with subject containing {subject_contains!r} and body containing {body_contains!r}")
