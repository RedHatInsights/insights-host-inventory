"""Verify audit records for host mutations and their transaction outcomes."""

import json
from copy import deepcopy
from datetime import UTC
from datetime import datetime
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from api import host as host_api
from app.logging import threadctx
from app.models import Host
from app.models import db
from app.serialization import serialize_canonical_facts
from jobs.host_reaper import run as host_reaper_run
from lib import host_delete
from tests.helpers.api_utils import build_facts_url
from tests.helpers.api_utils import build_host_checkin_url
from tests.helpers.api_utils import build_hosts_url
from tests.helpers.db_utils import DB_FACTS
from tests.helpers.db_utils import DB_FACTS_NAMESPACE
from tests.helpers.db_utils import minimal_db_host
from tests.helpers.test_utils import USER_IDENTITY

pytestmark = pytest.mark.usefixtures("restore_thread_context")

TAG = {"namespace": "test", "key": "env", "value": "private-tag-value"}


def records(output):
    return [json.loads(line) for line in output.getvalue().splitlines()]


def assert_user_event(event, *, action, resource_type, resource_id, outcome="success"):
    assert (event["action"], event["resource_type"], event["resource_id"]) == (action, resource_type, resource_id)
    assert event["outcome"] == outcome
    assert (event["principal_type"], event["principal"], event["org_id"]) == (
        "User",
        USER_IDENTITY["user"]["user_id"],
        USER_IDENTITY["org_id"],
    )


@pytest.fixture
def culled_audit_hosts(db_create_host):
    hosts = {}
    with patch("app.models.utils.datetime") as clock:
        clock.now.return_value = datetime(2023, 4, 2, tzinfo=UTC)
        for org_id in ("7654321", "1234567"):
            host = db_create_host(host=minimal_db_host(org_id=org_id, reporter="puptoo"))
            hosts[str(host.id)] = org_id
    return hosts


@pytest.fixture
def run_audited_reaper(
    flask_app, inventory_config, event_producer_mock, notification_event_producer_mock, monkeypatch
):
    monkeypatch.setattr(threadctx, "request_id", None, raising=False)

    def run(shutdown_handler=None):
        host_reaper_run(
            inventory_config,
            Mock(),
            db.session,
            event_producer_mock,
            notification_event_producer_mock,
            shutdown_handler or Mock(**{"shut_down.return_value": False}),
            flask_app,
        )

    return run


def assert_reaper_event(event, hosts, *, outcome):
    assert (event["action"], event["resource_type"], event["outcome"]) == ("DELETE", "host", outcome)
    assert (event["principal"], event["principal_type"]) == ("host-delete:REAPER", "SystemActor")
    assert event["org_id"] == hosts[event["resource_id"]]


def test_reaper_locks_selected_hosts_and_audits_each_tenant(
    run_audited_reaper, culled_audit_hosts, inventory_config, audit_output, monkeypatch, mocker
):
    inventory_config.host_delete_chunk_size = 10
    lock_rows = mocker.spy(type(Host.query), "with_for_update")
    original_delete = host_delete._delete_host

    def delete_with_competing_writer(session, host, identity, control_rule):
        with Session(db.engine) as other:
            other.execute(text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(OperationalError) as error:
                other.query(Host).filter_by(id=host.id, org_id=host.org_id).delete(synchronize_session=False)
            assert error.value.orig.pgcode == "55P03"
        return original_delete(session, host, identity, control_rule)

    monkeypatch.setattr(host_delete, "_delete_host", delete_with_competing_writer)
    run_audited_reaper()

    lock_rows.assert_called_once()
    lock_sql = str(lock_rows.spy_return.statement.compile(dialect=db.engine.dialect))
    host_table = Host.__table__.fullname
    assert f"ORDER BY {host_table}.org_id, {host_table}.id FOR UPDATE OF hosts" in lock_sql
    events = records(audit_output)
    assert len(events) == len(culled_audit_hosts)
    assert {event["resource_id"] for event in events} == set(culled_audit_hosts)
    for event in events:
        assert_reaper_event(event, culled_audit_hosts, outcome="success")


def test_reaper_interruption_rolls_back_only_the_current_batch(
    run_audited_reaper, culled_audit_hosts, inventory_config, audit_output
):
    inventory_config.host_delete_chunk_size = 1
    run_audited_reaper(Mock(**{"shut_down.side_effect": [False, True]}))

    committed, interrupted = records(audit_output)
    assert_reaper_event(committed, culled_audit_hosts, outcome="success")
    assert_reaper_event(interrupted, culled_audit_hosts, outcome="failure")
    assert interrupted["reason"] == "interrupted"
    (remaining,) = Host.query.all()
    assert str(remaining.id) == interrupted["resource_id"]


def test_reaper_audits_unavailable_kafka(
    run_audited_reaper, culled_audit_hosts, inventory_config, audit_output, mocker
):
    inventory_config.host_delete_chunk_size = 1
    mocker.patch.object(host_delete, "kafka_available", return_value=False)

    with pytest.raises(host_delete.KafkaException):
        run_audited_reaper()

    (event,) = records(audit_output)
    assert_reaper_event(event, culled_audit_hosts, outcome="failure")
    assert event["reason"] == "publication_unavailable"
    assert Host.query.count() == len(culled_audit_hosts)


@pytest.mark.usefixtures("event_producer_mock")
def test_patch_audits_each_host_after_commit_and_skips_noops(api_patch, db_create_host, audit_output, monkeypatch):
    hosts = [db_create_host(), db_create_host()]
    host_ids = {str(host.id) for host in hosts}
    original_commit = type(db.session()).commit
    commits = 0

    def commit(session):
        nonlocal commits
        assert len(records(audit_output)) == commits
        original_commit(session)
        commits += 1

    monkeypatch.setattr(type(db.session()), "commit", commit)
    url = build_hosts_url(hosts)
    body = {"display_name": "private-display-name"}
    status, _ = api_patch(url, body, extra_headers={"x-rh-insights-request-id": "patch-request"})
    assert status == 200
    first, second = records(audit_output)
    assert {first["resource_id"], second["resource_id"]} == host_ids
    for event in (first, second):
        assert_user_event(event, action="UPDATE", resource_type="host", resource_id=event["resource_id"])
        assert event["request_id"] == "patch-request"
    assert "private-display-name" not in audit_output.getvalue()

    status, _ = api_patch(url, body)
    assert status == 200
    assert records(audit_output) == [first, second]


@pytest.mark.usefixtures("event_producer_mock")
def test_patch_rollback_audits_failure(api_patch, db_create_host, db_get_host, audit_output, mocker):
    host = db_create_host()
    host_id, previous_name = str(host.id), host.display_name
    mocker.patch.object(type(db.session()), "commit", side_effect=RuntimeError("private-database-error"))

    status, _ = api_patch(build_hosts_url(host_id), {"display_name": "private-change"})

    assert status == 500
    (event,) = records(audit_output)
    assert_user_event(event, action="UPDATE", resource_type="host", resource_id=host_id, outcome="failure")
    assert event["reason"] == "mutation_failed"
    assert "private-" not in audit_output.getvalue()
    assert db_get_host(host_id).display_name == previous_name


@pytest.mark.usefixtures("event_producer_mock")
def test_facts_audit_identifies_host_and_namespace(api_put, db_create_host, audit_output):
    host_id = str(db_create_host(extra_data={"facts": deepcopy(DB_FACTS)}).id)
    status, _ = api_put(build_facts_url(host_id, DB_FACTS_NAMESPACE), {"private-key": "private-value"})

    assert status == 200
    (event,) = records(audit_output)
    assert_user_event(
        event, action="UPDATE", resource_type="host_facts", resource_id=f"{host_id}:{DB_FACTS_NAMESPACE}"
    )
    assert "private-" not in audit_output.getvalue()


@pytest.mark.usefixtures("event_producer_mock")
def test_checkin_audits_success(api_post, db_create_host, audit_output):
    host = db_create_host()
    host_id = str(host.id)
    status, _ = api_post(build_host_checkin_url(), serialize_canonical_facts(host, include_none=False))

    assert status == 201
    (event,) = records(audit_output)
    assert_user_event(event, action="CHECK_IN", resource_type="host", resource_id=host_id)


@pytest.mark.usefixtures("event_producer_mock")
def test_patch_publication_failure_keeps_committed_audit(api_patch, db_create_host, db_get_host, audit_output, mocker):
    host_id = str(db_create_host().id)
    mocker.patch.object(host_api, "_emit_patch_event", side_effect=RuntimeError("publication unavailable"))

    status, _ = api_patch(build_hosts_url(host_id), {"display_name": "committed-name"})

    assert status == 500
    (event,) = records(audit_output)
    assert_user_event(event, action="UPDATE", resource_type="host", resource_id=host_id)
    assert db_get_host(host_id).display_name == "committed-name"


def test_bulk_tags_audit_only_changed_hosts(api_post, db_create_host, audit_output):
    changed_id = str(db_create_host().id)
    unchanged_id = str(db_create_host(extra_data={"tags": {"test": {"env": [TAG["value"]]}}}).id)
    status, data = api_post("/tags", {"tags": [TAG], "host_id_list": [changed_id, unchanged_id]})

    assert status == 200
    assert data["processed_hosts"] == 2
    (event,) = records(audit_output)
    assert_user_event(event, action="UPDATE", resource_type="host_tags", resource_id=changed_id)
    assert TAG["value"] not in audit_output.getvalue()


def test_bulk_tags_count_only_committed_batches(
    api_post, db_create_host, db_get_host, inventory_config, audit_output, monkeypatch
):
    committed_id, failed_id = (db_create_host().id for _ in range(2))
    inventory_config.api_bulk_tag_host_batch_size = 1
    original_flush = type(db.session()).flush

    def flush(session, *args, **kwargs):
        if any(isinstance(host, Host) and host.id == failed_id for host in session.dirty):
            raise IntegrityError("private-query", {}, RuntimeError("private-database-error"))
        original_flush(session, *args, **kwargs)

    monkeypatch.setattr(type(db.session()), "flush", flush)
    status, data = api_post("/tags", {"tags": [TAG], "host_id_list": [str(committed_id), str(failed_id)]})

    assert status == 200
    assert data["processed_hosts"] == 1
    committed, failed = records(audit_output)
    assert_user_event(committed, action="UPDATE", resource_type="host_tags", resource_id=str(committed_id))
    assert_user_event(
        failed, action="UPDATE", resource_type="host_tags", resource_id=str(failed_id), outcome="failure"
    )
    assert failed["reason"] == "tag_update_failed"
    assert db_get_host(committed_id).tags == {"test": {"env": [TAG["value"]]}}
    assert db_get_host(failed_id).tags == {}


def test_bulk_tags_discard_partial_host_mutation(api_post, db_create_host, db_get_host, audit_output, monkeypatch):
    failed_id, committed_id = (db_create_host().id for _ in range(2))
    original_update = Host._update_tags_alt

    def update(host, tags):
        if host.id == failed_id:
            raise RuntimeError("private-partial-update")
        original_update(host, tags)

    monkeypatch.setattr(Host, "_update_tags_alt", update)
    status, data = api_post("/tags", {"tags": [TAG], "host_id_list": [str(failed_id), str(committed_id)]})

    assert status == 200
    assert data["processed_hosts"] == 1
    assert {event["resource_id"]: event["outcome"] for event in records(audit_output)} == {
        str(failed_id): "failure",
        str(committed_id): "success",
    }
    failed_host = db_get_host(failed_id)
    assert (failed_host.tags, failed_host.tags_alt) == ({}, [])


@pytest.mark.usefixtures("event_producer_mock", "notification_event_producer_mock")
@pytest.mark.parametrize("publication_fails", [False, True])
def test_delete_audits_transaction_outcome(
    publication_fails, api_delete_host, db_create_host, db_get_host, audit_output, monkeypatch, mocker
):
    host_id = str(db_create_host().id)
    original_commit = type(db.session()).commit

    def commit(session):
        assert records(audit_output) == []
        original_commit(session)

    monkeypatch.setattr(type(db.session()), "commit", commit)
    if publication_fails:
        mocker.patch.object(
            host_delete, "_send_delete_messages_for_batch", side_effect=RuntimeError("private-delete-error")
        )

    status, _ = api_delete_host(host_id)

    assert status == (500 if publication_fails else 200)
    (event,) = records(audit_output)
    outcome = "failure" if publication_fails else "success"
    assert_user_event(event, action="DELETE", resource_type="host", resource_id=host_id, outcome=outcome)
    assert event.get("reason") == ("delete_failed" if publication_fails else None)
    assert (db_get_host(host_id) is not None) == publication_fails
