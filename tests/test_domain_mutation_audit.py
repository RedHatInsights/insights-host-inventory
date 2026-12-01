"""Real SQL commit/rollback and formatted audit evidence for customer mutations."""

import json
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from sqlalchemy.orm import Session

from api import group as group_api
from app.auth.identity import Identity
from app.models import Group
from app.models import HostGroupAssoc
from app.models import db
from app.queue import host_mq
from app.serialization import serialize_canonical_facts
from lib import group_repository
from tests.helpers.api_utils import build_host_checkin_url
from tests.helpers.mq_utils import generate_kessel_workspace_message
from tests.helpers.test_utils import USER_IDENTITY
from tests.helpers.test_utils import generate_uuid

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


@pytest.mark.usefixtures("event_producer_mock")
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("operation", ["create", "rename", "move", "delete", "remove"])
def test_group_result(
    operation,
    fails,
    api_create_group,
    api_patch_group,
    api_delete_groups,
    api_remove_hosts_from_group,
    db_create_group,
    db_create_host,
    db_create_host_group_assoc,
    audit_output,
    monkeypatch,
):
    source_id = str(db_create_group("source").id)
    target_id = str(db_create_group("target").id)
    ungrouped_id = str(db_create_group("Ungrouped Hosts", ungrouped=True).id)
    host_id = str(db_create_host().id)
    db_create_host_group_assoc(host_id, source_id)
    if fails:
        fail_commit(monkeypatch, audit_output)
    if operation == "create":
        status, data = api_create_group({"name": "private-new-group", "host_ids": [host_id]}, extra_headers=HEADERS)
    elif operation == "rename":
        status, data = api_patch_group(source_id, {"name": "private-renamed"}, extra_headers=HEADERS)
    elif operation == "move":
        status, data = api_patch_group(target_id, {"host_ids": [host_id]}, extra_headers=HEADERS)
    elif operation == "delete":
        status, data = api_delete_groups([source_id], extra_headers=HEADERS)
    else:
        status, data = api_remove_hosts_from_group(source_id, [host_id], extra_headers=HEADERS)
    assert status == (500 if fails else {"create": 201, "delete": 204, "remove": 204}.get(operation, 200))
    events = assert_events(audit_output, "failure" if fails else "success")
    actual_group = str(HostGroupAssoc.query.filter_by(host_id=host_id).one().group_id)
    memberships = {(e["action"], e["resource_id"]) for e in events if e["resource_type"] == "group_membership"}
    if fails:
        assert actual_group == source_id
        assert Group.query.filter_by(name="source").count() == 1
        assert Group.query.filter_by(name="private-new-group").count() == 0
        assert not memberships
    elif operation == "rename":
        assert actual_group == source_id
        assert not memberships
    else:
        expected_group = data["id"] if operation == "create" else target_id if operation == "move" else ungrouped_id
        assert actual_group == expected_group
        assert memberships == {("DELETE", f"{source_id}:{host_id}"), ("CREATE", f"{expected_group}:{host_id}")}


@pytest.mark.usefixtures("event_producer_mock")
def test_workspace_acceptance_then_local_rollback(
    api_patch_group, inventory_config, db_create_group, audit_output, monkeypatch
):
    group_id = str(db_create_group("source").id)
    inventory_config.bypass_kessel = False
    monkeypatch.setattr(group_api, "patch_rbac_workspace", lambda *_args, **_kwargs: None)
    fail_commit(monkeypatch, audit_output)
    status, _ = api_patch_group(group_id, {"name": "private-new-name"}, extra_headers=HEADERS)
    assert status == 500
    accepted, rolled_back = records(audit_output)
    assert (accepted["action"], accepted["resource_type"], accepted["outcome"]) == (
        "REQUEST_UPDATE",
        "workspace_request",
        "success",
    )
    assert (rolled_back["action"], rolled_back["resource_type"], rolled_back["outcome"]) == (
        "UPDATE",
        "group",
        "failure",
    )
    assert accepted["resource_id"] == rolled_back["resource_id"] == group_id
    assert Group.query.filter_by(name="source").one()


@pytest.mark.usefixtures("event_producer_mock")
def test_group_publication_failure_keeps_committed_success(
    api_patch_group, db_create_group, audit_output, monkeypatch
):
    group_id = str(db_create_group("source").id)

    def publish(*_args, **_kwargs):
        raise RuntimeError("private-publication-error")

    monkeypatch.setattr(group_repository, "_process_host_changes", publish)
    status, _ = api_patch_group(group_id, {"name": "private-new-name"}, extra_headers=HEADERS)
    assert status == 500
    (event,) = assert_events(audit_output, "success")
    assert event["resource_id"] == group_id
    assert Group.query.filter_by(name="private-new-name").one()


@pytest.mark.usefixtures("event_producer_mock")
def test_external_ungrouped_creation_is_not_attributed_to_api(
    api_delete_groups, db_create_group, audit_output, monkeypatch
):
    group_id = str(db_create_group("source").id)
    external_id = generate_uuid()

    def get_external(identity):
        with Session(db.engine) as other:
            other.add(Group(id=UUID(external_id), name="Ungrouped Hosts", org_id=identity.org_id, ungrouped=True))
            other.commit()
        return db.session.get(Group, UUID(external_id))

    monkeypatch.setattr(group_repository, "get_or_create_ungrouped_hosts_group_for_identity", get_external)
    status, _ = api_delete_groups([group_id], extra_headers=HEADERS)
    assert status == 204
    (event,) = assert_events(audit_output, "success")
    assert (event["action"], event["resource_id"]) == ("DELETE", group_id)
    assert db.session.get(Group, UUID(external_id)) is not None


@pytest.mark.usefixtures("event_producer_mock")
def test_concurrent_membership_move_is_not_attributed_to_rename(
    api_patch_group, db_create_group, db_create_host, db_create_host_group_assoc, audit_output, monkeypatch
):
    source_id = str(db_create_group("source").id)
    target_id = str(db_create_group("target").id)
    host_id = str(db_create_host().id)
    db_create_host_group_assoc(host_id, source_id)
    original = Group.patch

    def patch(group, data):
        with Session(db.engine) as other:
            other.query(HostGroupAssoc).filter_by(host_id=host_id).update({"group_id": UUID(target_id)})
            other.commit()
        return original(group, data)

    monkeypatch.setattr(Group, "patch", patch)
    status, _ = api_patch_group(source_id, {"name": "private-new-name"}, extra_headers=HEADERS)
    assert status == 200
    (event,) = assert_events(audit_output, "success")
    assert (event["action"], event["resource_type"], event["resource_id"]) == ("UPDATE", "group", source_id)
    assert str(HostGroupAssoc.query.filter_by(host_id=host_id).one().group_id) == target_id


def test_concurrent_group_delete_is_not_attributed_to_observer(db_create_group, audit_output):
    group_id = str(db_create_group("source").id)
    with group_repository._audited_group_transaction([group_id], Identity(USER_IDENTITY), "DELETE"):
        with Session(db.engine) as other:
            other.query(Group).filter_by(id=UUID(group_id)).delete()
            other.commit()
    assert records(audit_output) == []
    assert db.session.get(Group, UUID(group_id)) is None


def test_concurrent_group_update_is_not_attributed_to_observer(db_create_group, audit_output):
    group_id = str(db_create_group("source").id)
    with group_repository._audited_group_transaction([group_id], Identity(USER_IDENTITY), "UPDATE"):
        with Session(db.engine) as other:
            other.query(Group).filter_by(id=UUID(group_id)).update({"name": "external-name"})
            other.commit()
    assert records(audit_output) == []


@pytest.mark.usefixtures("flask_app")
def test_group_created_elsewhere_but_deleted_here_is_audited(audit_output):
    group_id = generate_uuid()
    identity = Identity(USER_IDENTITY)
    with group_repository._audited_group_transaction([group_id], identity, "DELETE"):
        with Session(db.engine) as other:
            other.add(Group(id=UUID(group_id), name="external", org_id=identity.org_id))
            other.commit()
        assert group_repository._delete_group(db.session.get(Group, UUID(group_id)), identity)
    events = records(audit_output)
    assert ("DELETE", group_id) in {(e["action"], e["resource_id"]) for e in events}
    assert db.session.get(Group, UUID(group_id)) is None


@pytest.mark.usefixtures("event_producer_mock")
def test_group_membership_noops_have_no_metadata_event(
    api_patch_group,
    api_remove_hosts_from_group,
    db_create_group,
    db_create_host,
    db_create_host_group_assoc,
    audit_output,
):
    group_id = str(db_create_group("source").id)
    db_create_group("Ungrouped Hosts", ungrouped=True)
    host_id = str(db_create_host().id)
    nonmember_id = str(db_create_host().id)
    db_create_host_group_assoc(host_id, group_id)
    assert api_patch_group(group_id, {"host_ids": [host_id]})[0] == 200
    assert api_remove_hosts_from_group(group_id, [nonmember_id])[0] == 404
    assert records(audit_output) == []


@pytest.mark.parametrize(
    "message_spans,tracing_enabled,operations,failure",
    [
        (True, True, ("create",), None),
        (False, True, ("create", "update"), None),
        (False, False, ("create",), None),
        (True, True, ("create", "update"), "workspace_commit"),
        (True, True, ("create", "update"), "batch_commit"),
        (True, True, ("create", "create"), "batch_commit"),
    ],
)
def test_workspace_commits_preserve_actual_outcomes(
    message_spans,
    tracing_enabled,
    operations,
    failure,
    flask_app,
    event_producer_mock,
    notification_event_producer_mock,
    audit_output,
    monkeypatch,
    otel_provider,
):
    provider, _ = otel_provider()
    monkeypatch.setattr(host_mq, "tracer", provider.get_tracer(__name__))
    monkeypatch.setattr(host_mq, "OTEL_MQ_ENABLED", tracing_enabled)
    monkeypatch.setattr(host_mq, "OTEL_MQ_MESSAGE_SPANS_ENABLED", message_spans)
    consumer = host_mq.WorkspaceMessageConsumer(
        MagicMock(), flask_app, event_producer_mock, notification_event_producer_mock
    )
    messages = []
    group_ids = []
    for index, operation in enumerate(operations, 1):
        group_id = generate_uuid() if operation == "create" else group_ids[-1]
        group_ids.append(group_id)
        msg = MagicMock()
        msg.value.return_value = json.dumps(
            generate_kessel_workspace_message(operation, group_id, f"workspace-{index}")
        )
        msg.headers.return_value = [
            ("request_id", f"request-{index}".encode()),
            ("traceparent", f"00-{index:032x}-{index:016x}-01".encode()),
        ]
        if not tracing_enabled:
            msg.headers.return_value.append(("binary-metadata", b"\xff"))
        msg.topic.return_value = "workspace-audit-test"
        messages.append(msg)
    original = type(db.session()).commit
    commits = 0
    batch_commit = 2 if "update" in operations else 1

    def commit(session):
        nonlocal commits
        if not session.in_nested_transaction():
            commits += 1
            if commits == 1:
                assert records(audit_output) == []
            if (failure == "workspace_commit" and commits == 1) or (
                failure == "batch_commit" and commits == batch_commit
            ):
                raise RuntimeError("private-workspace-commit-error")
        original(session)

    monkeypatch.setattr(type(db.session()), "commit", commit)
    monkeypatch.setattr(consumer, "post_process_rows", lambda: None)
    if failure == "batch_commit":
        with pytest.raises(RuntimeError, match="private-workspace-commit-error"):
            consumer._run_batch(messages)
    else:
        consumer._run_batch(messages)
    events = records(audit_output)
    rolled_back = failure == "workspace_commit" or (failure == "batch_commit" and batch_commit == 1)
    assert [event["outcome"] for event in events] == ["failure" if rolled_back else "success"] * len(operations)
    assert commits == batch_commit
    for index, event in enumerate(events, 1):
        assert event["principal"] == "workspace-consumer"
        assert event["principal_type"] == "SystemActor"
        assert event["org_id"] == USER_IDENTITY["org_id"]
        assert event["request_id"] == f"request-{index}"
        assert event["trace_id"] == f"{index:032x}"
        assert bool(event["span_id"]) == message_spans
        assert event["resource_id"] == group_ids[index - 1]
    for group_id in set(group_ids):
        assert (db.session.get(Group, UUID(group_id)) is None) == rolled_back
    assert consumer.consumer.commit.called == (failure != "batch_commit")
