"""Real SQL commit/rollback and formatted audit evidence for customer mutations."""

import json

import pytest

from app.models import db
from app.serialization import serialize_canonical_facts
from tests.helpers.api_utils import build_host_checkin_url
from tests.helpers.test_utils import USER_IDENTITY

pytestmark = pytest.mark.usefixtures("restore_thread_context")

USER_ID = USER_IDENTITY["user"]["user_id"]
HEADERS = {"x-rh-insights-request-id": "domain-request"}


def records(output):
    return [json.loads(line) for line in output.getvalue().splitlines()]


def assert_events(output, outcome):
    events = records(output)
    assert events
    for event in events:
        assert event["outcome"] == outcome
        assert event["principal"] == USER_ID
        assert event["principal_type"] == "User"
        assert event["org_id"] == USER_IDENTITY["org_id"]
        assert event["request_id"] == "domain-request"
        assert event["logger"] == "inventory.audit"
        assert event["timestamp"].endswith("+00:00")
    assert "private-" not in output.getvalue()
    assert USER_IDENTITY["user"]["email"] not in output.getvalue()
    return events


def fail_commit(monkeypatch, output):
    def commit(_session):
        assert not [event for event in records(output) if event["resource_type"] != "workspace_request"]
        raise RuntimeError("private-commit-error")

    monkeypatch.setattr(type(db.session()), "commit", commit)


@pytest.mark.usefixtures("event_producer_mock")
@pytest.mark.parametrize("fails", [False, True])
def test_checkin_result(fails, api_post, db_create_host, db_get_host, audit_output, monkeypatch):
    host = db_create_host()
    host_id, previous = str(host.id), host.last_check_in
    body = serialize_canonical_facts(host, include_none=False)
    if fails:
        fail_commit(monkeypatch, audit_output)
    status, _ = api_post(build_host_checkin_url(), body, extra_headers=HEADERS)
    assert status == (500 if fails else 201)
    (event,) = assert_events(audit_output, "failure" if fails else "success")
    assert (event["action"], event["resource_type"], event["resource_id"]) == ("CHECK_IN", "host", host_id)
    assert (db_get_host(host_id).last_check_in == previous) == fails
