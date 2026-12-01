from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from unittest import mock

import pytest
from connexion import FlaskApp
from psycopg2.errors import DeadlockDetected
from psycopg2.errors import UniqueViolation
from pytest_mock import MockerFixture
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm.exc import StaleDataError

from app.exceptions import ValidationException
from app.models import Group
from app.models import Host
from app.models import db
from app.queue.event_producer import EventProducer
from app.queue.host_mq import MAX_RETRIES
from app.queue.host_mq import IngressMessageConsumer
from app.queue.host_mq import SystemProfileMessageConsumer
from app.queue.host_mq import WorkspaceMessageConsumer
from tests.helpers.mq_utils import FakeMessage
from tests.helpers.mq_utils import generate_kessel_workspace_message
from tests.helpers.mq_utils import wrap_message
from tests.helpers.test_utils import SYSTEM_IDENTITY
from tests.helpers.test_utils import generate_uuid
from tests.helpers.test_utils import get_platform_metadata
from tests.helpers.test_utils import minimal_host


@pytest.mark.parametrize("consumer_type", [IngressMessageConsumer, SystemProfileMessageConsumer])
def test_partial_profile_update_rolls_back_one_message(
    consumer_type,
    flask_app,
    event_producer_mock,
    notification_event_producer_mock,
    db_create_host,
    db_get_host,
    monkeypatch,
):
    healthy, rejected = [db_create_host(extra_data={"system_profile_facts": {"number_of_cpus": 1}}) for _ in range(2)]
    rejected_id, original_name = rejected.id, rejected.display_name
    original_update = Host._add_or_update_normalized_system_profiles

    def update_profile(host, data):
        if host.id == rejected_id and host in db.session:
            host.display_name = "uncommitted name"
            host.static_system_profile.number_of_cpus = 99
            raise ValidationException("invalid normalized update")
        return original_update(host, data)

    monkeypatch.setattr(Host, "_add_or_update_normalized_system_profiles", update_profile)
    kafka = mock.Mock()
    kafka.consume.return_value = [
        FakeMessage(
            message=json.dumps(
                wrap_message(
                    minimal_host(
                        id=str(host.id),
                        org_id=host.org_id,
                        insights_id=str(host.insights_id),
                        system_profile={"number_of_cpus": 4},
                    ).data(),
                    platform_metadata=get_platform_metadata(),
                )
            )
        )
        for host in (healthy, rejected)
    ]
    consumer = consumer_type(kafka, flask_app, event_producer_mock, notification_event_producer_mock)
    consumer.event_loop(mock.Mock(side_effect=[False, True]))

    assert db_get_host(rejected_id).display_name == original_name
    assert db_get_host(rejected_id).static_system_profile.number_of_cpus == 1
    assert db_get_host(healthy.id).static_system_profile.number_of_cpus == 4
    kafka.commit.assert_called_once_with(asynchronous=False)


def test_workspace_create_survives_later_batch_rollback(
    flask_app, event_producer_mock, notification_event_producer_mock, monkeypatch
):
    workspace_id = generate_uuid()
    msg = FakeMessage(message=json.dumps(generate_kessel_workspace_message("create", workspace_id, "workspace")))
    consumer = WorkspaceMessageConsumer(mock.Mock(), flask_app, event_producer_mock, notification_event_producer_mock)
    commit = mock.Mock(wraps=db.session.commit, side_effect=[mock.DEFAULT, RuntimeError("final commit failed")])
    monkeypatch.setattr(db.session, "commit", commit)
    with pytest.raises(RuntimeError, match="final commit failed"):
        consumer._run_batch([msg])
    assert Group.query.filter_by(id=workspace_id).one().name == "workspace"
    consumer.consumer.commit.assert_not_called()


@mock.patch.object(
    IngressMessageConsumer,
    "handle_message",
    return_value=None,
    side_effect=(
        None,
        ValidationException("malformed host data"),
        None,
    ),
)
def test_event_loop_exception_handling(handle_message_mock, mocker, event_producer, flask_app):
    """
    Test to ensure that an exception in message handler method does not cause the
    event loop to stop processing messages
    """
    fake_consumer = mocker.Mock()
    fake_consumer.consume.return_value = [FakeMessage()]

    fake_notification_event_producer = None
    consumer = IngressMessageConsumer(fake_consumer, flask_app, event_producer, fake_notification_event_producer)
    consumer.event_loop(mocker.Mock(side_effect=(False, False, False, True)))

    assert handle_message_mock.call_count == 3
    assert fake_consumer.commit.call_count == 3


@pytest.mark.parametrize(
    "failure", [TimeoutError("RBAC unavailable"), json.JSONDecodeError("invalid response", "", 0)]
)
def test_event_loop_leaves_offsets_uncommitted_on_unexpected_failure(failure, mocker, event_producer, flask_app):
    kafka = mocker.Mock()
    kafka.consume.return_value = [FakeMessage()]
    consumer = IngressMessageConsumer(kafka, flask_app, event_producer, mocker.Mock())
    mocker.patch.object(consumer, "handle_message", side_effect=failure)

    with pytest.raises(type(failure)):
        consumer.event_loop(mocker.Mock(side_effect=[False, True]))

    kafka.commit.assert_not_called()


def test_event_loop_acknowledges_malformed_kafka_json(mocker, event_producer, flask_app):
    kafka = mocker.Mock()
    kafka.consume.return_value = [FakeMessage(message="{")]
    consumer = IngressMessageConsumer(kafka, flask_app, event_producer, mocker.Mock())

    consumer.event_loop(mocker.Mock(side_effect=[False, True]))

    kafka.commit.assert_called_once_with(asynchronous=False)


def test_event_loop_counts_handler_database_retry_once(mocker, event_producer, flask_app):
    kafka = mocker.Mock()
    kafka.consume.return_value = [FakeMessage()]
    consumer = IngressMessageConsumer(kafka, flask_app, event_producer, mocker.Mock())
    handler = mocker.patch.object(consumer, "handle_message", side_effect=[InvalidRequestError("retry"), None])
    failures = mocker.patch("app.queue.host_mq.metrics.ingress_message_handler_failure.inc")

    consumer.event_loop(mocker.Mock(side_effect=[False, True]))

    assert handler.call_count == 2
    kafka.consume.assert_called_once()
    kafka.commit.assert_called_once_with(asynchronous=False)
    failures.assert_called_once()


@mock.patch.object(IngressMessageConsumer, "handle_message", return_value=None, side_effect=None)
def test_event_loop_with_error_message_handling(handle_message_mock, mocker, event_producer, flask_app):
    """
    Test to ensure that event loop does not stop processing messages when
    consumer.poll() gets an error in message handler method.
    """
    fake_consumer = mocker.Mock(**{"consume.side_effect": [[FakeMessage()], [FakeMessage("oops")], [FakeMessage()]]})
    fake_notification_event_producer = None

    consumer = IngressMessageConsumer(fake_consumer, flask_app, event_producer, fake_notification_event_producer)
    consumer.event_loop(mocker.Mock(side_effect=(False, False, False, True)))

    assert handle_message_mock.call_count == 2


@pytest.mark.parametrize(
    "error_factory",
    [
        pytest.param(InvalidRequestError, id="InvalidRequestError"),
        pytest.param(StaleDataError, id="StaleDataError"),
        pytest.param(UniqueViolation, id="UniqueViolation"),
        pytest.param(lambda msg: IntegrityError(None, None, Exception(msg)), id="IntegrityError"),
        pytest.param(lambda msg: OperationalError(msg, None, DeadlockDetected()), id="DeadlockDetected"),
    ],
)
def test_event_loop_handles_invalid_request_error_gracefully(
    mocker: MockerFixture,
    event_producer: EventProducer,
    notification_event_producer: EventProducer,
    flask_app: FlaskApp,
    error_factory: Callable[[str], BaseException],
):
    """
    Test to ensure that InvalidRequestErrors and StaleDataErrors during
    session commit are handled gracefully with retry logic and do not cause the pod to crash.
    The batch should be retried up to MAX_RETRIES times before giving up and moving to the next batch.
    """
    # Create a fake consumer that returns messages for:
    # - 1 consume for first batch (retries replay the same messages)
    # - 1 consume for second batch
    # - empty list to exit
    fake_consumer = mocker.Mock(
        **{
            "consume.side_effect": [
                [FakeMessage()],  # First batch
                [FakeMessage()],  # Second batch
                [],  # Exit
            ]
        }
    )
    consumer = IngressMessageConsumer(fake_consumer, flask_app, event_producer, notification_event_producer)

    # Mock handle_message to return None (successful processing) to avoid validation errors
    # that would add extra metric increments
    mocker.patch.object(consumer, "handle_message", return_value=None)

    # Mock the session commit to raise error MAX_RETRIES times for first batch (all retries fail),
    # then succeed on second batch, with extra None values for potential teardown calls
    commit_mock = mocker.patch(
        "app.queue.host_mq.db.session.commit",
        side_effect=[
            # First batch: fail MAX_RETRIES times (all retries exhausted)
            *[error_factory("This Session's transaction has been rolled back") for _ in range(MAX_RETRIES)],
            # Second batch: succeed
            None,
            # Extra None values for potential additional calls (teardown, etc.)
            None,
            None,
            None,
        ],
    )
    rollback_mock = mocker.patch("app.queue.host_mq.db.session.rollback")

    # Mock the metrics to verify it's called
    metrics_mock = mocker.patch("app.queue.host_mq.metrics.ingress_message_handler_failure.inc")

    # Run the event loop for 3 iterations (first batch fails all retries, second succeeds, third exits)
    consumer.event_loop(mocker.Mock(side_effect=[False, False, False, True]))

    # Verify that the failure metric was incremented 5 times for the 5 failed attempts
    assert metrics_mock.call_count == 5
    # Verify that rollback was called at least once for each failed attempt
    # (may be called multiple times per attempt due to session_guard also calling rollback)
    assert rollback_mock.call_count >= 5
    # Verify that the event loop continued and processed the second batch successfully
    # (5 failed commits + at least 1 successful commit from second batch)
    assert commit_mock.call_count >= 6
    # First batch consumed once (retries replay in memory); second batch + empty exit poll.
    assert fake_consumer.consume.call_count == 3


@pytest.mark.parametrize("error_type", (InvalidRequestError, StaleDataError))
def test_event_loop_retries_and_succeeds_on_session_error(
    mocker: MockerFixture,
    event_producer: EventProducer,
    notification_event_producer: EventProducer,
    flask_app: FlaskApp,
    error_type: type[BaseException],
):
    """
    Test to ensure that the retry logic works when a database session error occurs
    but succeeds on a subsequent retry attempt (before max retries is reached).
    """
    # Create a fake consumer that returns messages for:
    # - 1 consume for first batch (retries replay the same messages)
    # - 1 consume for second batch
    # - empty list to exit
    fake_consumer = mocker.Mock(
        **{
            "consume.side_effect": [
                [FakeMessage()],  # First batch
                [FakeMessage()],  # Second batch
                [],  # Exit
            ]
        }
    )
    consumer = IngressMessageConsumer(fake_consumer, flask_app, event_producer, notification_event_producer)

    # Mock handle_message to return None (successful processing) to avoid validation errors
    # that would add extra metric increments
    mocker.patch.object(consumer, "handle_message", return_value=None)

    # Mock the session commit to raise error 2 times for first batch, then succeed on 3rd attempt,
    # with extra None values for potential teardown calls
    commit_mock = mocker.patch(
        "app.queue.host_mq.db.session.commit",
        side_effect=[
            # First batch: fail twice, succeed on third attempt
            error_type("This Session's transaction has been rolled back"),
            error_type("This Session's transaction has been rolled back"),
            None,  # Success on retry
            # Second batch: succeed immediately
            None,
            # Extra None values for potential additional calls (teardown, etc.)
            None,
            None,
        ],
    )
    rollback_mock = mocker.patch("app.queue.host_mq.db.session.rollback")

    # Mock the metrics to verify it's called
    metrics_mock = mocker.patch("app.queue.host_mq.metrics.ingress_message_handler_failure.inc")

    # Run the event loop for 3 iterations
    consumer.event_loop(mocker.Mock(side_effect=[False, False, False, True]))

    # Verify that the failure metric was incremented 2 times for the 2 failed attempts
    assert metrics_mock.call_count == 2
    # Verify that rollback was called at least once for each failed attempt
    # (may be called multiple times per attempt due to session_guard also calling rollback)
    assert rollback_mock.call_count >= 2
    # Verify that commit was called at least 4 times total:
    # - 2 failed attempts + 1 successful retry for first batch
    # - at least 1 successful commit for second batch
    assert commit_mock.call_count >= 4
    # First batch consumed once (retries replay in memory); second batch + empty exit poll.
    assert fake_consumer.consume.call_count == 3


def test_event_loop_replays_failed_batch_without_reconsuming(
    mocker: MockerFixture,
    event_producer: EventProducer,
    notification_event_producer: EventProducer,
    flask_app: FlaskApp,
):
    """Failed batches must be replayed in-memory; retries should not call consume() again."""
    batch_msg_1 = FakeMessage(message='{"msg": 1}')
    batch_msg_2 = FakeMessage(message='{"msg": 2}')
    batch = [batch_msg_1, batch_msg_2]

    fake_consumer = mocker.Mock(**{"consume.side_effect": [batch, []]})
    consumer = IngressMessageConsumer(fake_consumer, flask_app, event_producer, notification_event_producer)

    handle_calls: list[str] = []

    def handle_message_side_effect(message, headers=None):  # noqa: ARG001
        handle_calls.append(message)
        if len(handle_calls) == 2:
            raise OperationalError("deadlock detected", None, DeadlockDetected())
        return None

    mocker.patch.object(consumer, "handle_message", side_effect=handle_message_side_effect)

    consumer.event_loop(mocker.Mock(side_effect=[False, True]))

    assert fake_consumer.consume.call_count == 1
    assert handle_calls == ['{"msg": 1}', '{"msg": 2}', '{"msg": 1}', '{"msg": 2}']


@pytest.mark.parametrize(
    "additional_fields",
    (
        {"account_number": SYSTEM_IDENTITY["account_number"]},
        {},
    ),
)
@mock.patch.object(WorkspaceMessageConsumer, "handle_message")
@mock.patch.object(WorkspaceMessageConsumer, "post_process_rows")
def test_workspace_mq_event_loop(handle_message_mock, post_process_rows_mock, flask_app, mocker, additional_fields):
    message = {
        "operation": "create",
        "org_id": SYSTEM_IDENTITY["org_id"],
        "workspace": {
            "id": str(generate_uuid()),
            "name": "test",
            "type": "standard",
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
        },
        **additional_fields,
    }

    fake_consumer = mocker.Mock()
    fake_consumer.consume.return_value = [FakeMessage(message=json.dumps(message))]

    consumer = WorkspaceMessageConsumer(fake_consumer, flask_app, mocker.Mock(), mocker.Mock())

    # Make sure it properly calls handle_message, and does not error out
    consumer.event_loop(interrupt=mocker.Mock(side_effect=(False, True)))
    handle_message_mock.assert_called_once()
    post_process_rows_mock.assert_called_once()
