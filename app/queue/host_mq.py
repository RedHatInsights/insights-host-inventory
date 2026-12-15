from __future__ import annotations

import base64
import json
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
from functools import partial
from typing import Any
from typing import ClassVar
from typing import override
from uuid import UUID

from confluent_kafka import Consumer
from confluent_kafka import Message
from connexion import FlaskApp
from flask_sqlalchemy.model import Model
from marshmallow import Schema
from marshmallow import ValidationError
from marshmallow import fields
from marshmallow import validate
from opentelemetry import context as otel_context_api
from opentelemetry import trace as trace_api
from opentelemetry.context import Context as OtelContext
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.propagate import extract as otel_extract
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import SpanKind
from opentelemetry.trace import StatusCode
from psycopg2.errors import UniqueViolation
from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm.exc import StaleDataError

from api.cache import delete_cached_system
from api.cache import delete_cached_system_keys
from api.cache import get_org_cache_generation
from api.cache import get_system_cache_generations
from api.cache import set_cached_system
from api.cache_key import make_system_cache_key
from api.staleness_query import get_staleness_obj
from app.audit import AuditEvent
from app.audit import capture_audit_context
from app.audit import guard_audit_logging
from app.audit import log_audit_event
from app.auth.identity import Identity
from app.auth.identity import IdentityType
from app.auth.identity import create_mock_identity_with_org_id
from app.common import inventory_config
from app.config import DEFAULT_INSIGHTS_ID
from app.config import ID_FACTS
from app.exceptions import InventoryException
from app.exceptions import OutboxSaveException
from app.exceptions import ValidationException
from app.instrumentation import log_add_host_attempt
from app.instrumentation import log_add_host_failure
from app.instrumentation import log_add_update_host_succeeded
from app.instrumentation import log_create_group_via_mq
from app.instrumentation import log_db_access_failure
from app.instrumentation import log_delete_groups_via_mq
from app.instrumentation import log_host_app_data_upsert_via_mq
from app.instrumentation import log_update_group_via_mq
from app.instrumentation import log_update_system_profile_failure
from app.instrumentation import log_update_system_profile_success
from app.logging import get_logger
from app.logging import threadctx
from app.models import Host
from app.models import HostGroupAssoc
from app.models import LimitedHostSchema
from app.models import db
from app.models import host_app_data
from app.models import schemas as model_schemas
from app.models.system_profile_static import HostStaticSystemProfile
from app.models.utils import StalenessCache
from app.models.utils import profile_value_changed
from app.payload_tracker import PayloadTrackerContext
from app.payload_tracker import PayloadTrackerProcessingContext
from app.payload_tracker import get_payload_tracker
from app.queue import metrics
from app.queue.enums import ConsumerApplication
from app.queue.event_producer import EventProducer
from app.queue.events import HOST_EVENT_TYPE_CREATED
from app.queue.events import EventType
from app.queue.events import build_event_and_headers
from app.queue.events import operation_results_to_event_type
from app.queue.mq_common import common_message_parser
from app.queue.mq_common import decode_kafka_headers
from app.queue.notifications import NotificationType
from app.queue.notifications import send_notification
from app.serialization import deserialize_host
from app.serialization import normalize_canonical_facts
from app.serialization import remove_null_canonical_facts
from app.serialization import serialize_host
from app.serialization import serialize_uuid
from app.staleness_serialization import AttrDict
from app.telemetry import OTEL_MQ_ENABLED
from app.telemetry import OTEL_MQ_MESSAGE_SPANS_ENABLED
from app.telemetry import OTEL_MQ_SLOW_MESSAGE_MS
from app.telemetry import get_tracer
from app.telemetry import use_otel_context
from lib import group_repository
from lib import host_app_repository
from lib import host_repository
from lib.db import is_deadlock_error
from lib.db import no_expire_on_commit
from lib.db import pg_notify
from lib.db import raw_db_connection
from lib.db import workspace_channel
from lib.feature_flags import FLAG_HBI_DEDUP_IGNORE_INSIGHTS_ID
from lib.feature_flags import FLAG_INVENTORY_REJECT_RHSM_PAYLOADS
from lib.feature_flags import get_flag_value
from lib.group_repository import UngroupedGroupCache
from lib.host_repository import host_exists
from lib.host_repository import insights_id_owner_has_multiple_hosts
from utils.system_profile_log import extract_host_dict_sp_to_log

logger = get_logger(__name__)
tracer = get_tracer(__name__)

CONSUMER_POLL_TIMEOUT_SECONDS = 0.5
MAX_RETRIES = 5


SYSTEM_IDENTITY = {"auth_type": "cert-auth", "system": {"cert_type": "system"}, "type": "System"}


class NullConsumer:
    # ruff: noqa: ARG002
    """Mock consumer that doesn't consume messages when in replica cluster"""

    def __init__(self, config):
        logger.info("Starting NullConsumer() - Kafka operations disabled in replica cluster")
        self.config = config

    def consume(self, num_messages=1, timeout=1.0):
        logger.debug("NullConsumer: Skipping message consumption in replica cluster")
        return []  # Return empty list to prevent processing

    def subscribe(self, topics):
        logger.debug("NullConsumer: Skipping subscription to topics in replica cluster: %s", topics)
        # Do nothing

    def close(self):
        logger.debug("NullConsumer: Closing (no-op)")


def create_consumer(config):
    """Factory function to create appropriate kafka consumer"""
    if config.replica_namespace:
        return NullConsumer(config)
    consumer = Consumer(
        {
            "group.id": config.host_ingress_consumer_group,
            "bootstrap.servers": config.bootstrap_servers,
            "auto.offset.reset": "earliest",
            **config.kafka_consumer,
        }
    )
    return consumer


class HostOperationSchema(Schema):
    operation = fields.Str(required=True)
    operation_args = fields.Dict()
    platform_metadata = fields.Dict()
    data = fields.Dict(required=True)


class WorkspaceSchema(Schema):
    id = fields.UUID(required=True)
    name = fields.Str(required=True)
    type = fields.Str()
    created = fields.DateTime()
    modified = fields.DateTime()


class WorkspaceOperationSchema(Schema):
    operation = fields.Str(required=True)
    org_id = fields.Str(required=True)
    account_number = fields.Str(required=False, load_default=None)
    workspace = fields.Nested(WorkspaceSchema)


class DebeziumEnvelopeSchema(Schema):
    schema = fields.Dict(required=True)
    payload = fields.Str(required=True)


class HostAppDataSchema(Schema):
    id = fields.UUID(required=True)
    data = fields.Dict(required=True)


class HostAppOperationSchema(Schema):
    org_id = fields.Str(required=True, validate=validate.Length(min=1, max=36))
    timestamp = fields.DateTime(required=True)
    hosts = fields.List(fields.Nested(HostAppDataSchema), required=True)


# Helper class to facilitate batch operations
class OperationResult:
    def __init__(
        self,
        row: Model,
        pm: dict[str, Any] | None,
        so: AttrDict | None,
        et: EventType | None,
        sl: Callable,
    ):
        self.row = row
        self.platform_metadata = pm
        self.staleness_object = so
        self.event_type = et
        self.success_logger = sl
        self.application: str | None = None
        self.request_id: str | None = None
        self.org_id: str | None = None
        self.staleness_org_generation: int | None = None
        self.persisted_host_ids: list[UUID] = []
        self.committed_at_ns: int | None = None
        self.otel_context: OtelContext | None = None
        self.otel_span = None
        self.audit_events: list[AuditEvent] = []

    def record_ingestion_completion(self, application: str, milestone: str, completed_at_ns: int) -> None:
        """Report committed hosts using the identity captured for this message."""
        if (
            self.committed_at_ns is None
            or not self.request_id
            or not self.org_id
            or self.otel_span is None
            or not self.otel_span.is_recording()
        ):
            return
        for host_id in self.persisted_host_ids:
            attrs = {
                "rh.ingestion.application": application,
                "rh.ingestion.milestone": milestone,
                "rh.ingestion.outcome": "processed",
                "rh.request_id": self.request_id,
                "rh.org_id": self.org_id,
                "rh.host_id": str(host_id),
            }
            try:
                if len(self.persisted_host_ids) == 1:
                    self.otel_span.add_event("rh.ingestion.completed", attributes=attrs, timestamp=completed_at_ns)
                else:
                    # One carrier per host avoids the SDK event limit on large batches.
                    span = tracer.start_span(
                        "hbi.ingestion.completed",
                        context=self.otel_context,
                        attributes=attrs,
                        start_time=completed_at_ns,
                    )
                    try:
                        span.add_event("rh.ingestion.completed", attributes=attrs, timestamp=completed_at_ns)
                    finally:
                        span.end(end_time=completed_at_ns)
            except Exception:
                logger.exception(
                    "Unable to record ingestion completion",
                    extra={"application": application, "milestone": milestone, "host_id": str(host_id)},
                )


class HBIMessageConsumerBase:
    _has_upstream_trace: ClassVar[bool] = False
    _include_message_error_details: ClassVar[bool] = True

    def __init__(
        self,
        consumer: Consumer,
        flask_app: FlaskApp,
        event_producer: EventProducer,
        notification_event_producer: EventProducer,
    ) -> None:
        self.consumer = consumer
        self.flask_app = flask_app
        self.event_producer = event_producer
        self.notification_event_producer = notification_event_producer
        self.processed_rows: list[OperationResult | None] = []
        self._is_retry = False
        self._messages_pending_retry: list | None = None
        self._producer_ctx: OtelContext | None = None

    @property
    def success_metric(self):
        """
        Property that returns the success counter metric for this consumer.
        Subclasses can override to use consumer-specific metrics.
        """
        return metrics.ingress_message_handler_success

    @property
    def failure_metric(self):
        """
        Property that returns the failure counter metric for this consumer.
        Subclasses can override to use consumer-specific metrics.
        """
        return metrics.ingress_message_handler_failure

    def process_message(self, *args, **kwargs):
        raise NotImplementedError("Not implemented in the HBIMessageConsumerBase class")

    def handle_message(
        self, message: str | bytes | dict[str, Any], headers: list[tuple[str, bytes]] | None = None
    ) -> OperationResult | None:
        """
        Process a message from Kafka.

        Subclasses must override this method and should apply their own
        timing metric decorator (e.g., @metrics.ingress_message_handler_time.time())

        Returns an OperationResult on success, or None if the message was
        consumed but no action was needed (e.g. idempotent duplicate, stale update).
        """
        raise NotImplementedError("Not implemented in the HBIMessageConsumerBase class")

    def post_process_rows(self) -> None:
        pass  # No action is taken by default

    def _end_all_deferred_spans(self, error: Exception | None = None) -> None:
        """End deferred mq.process spans with the identity captured per message.

        Used as a safety net on error paths (flush/commit failure) and after
        post_process_rows. If an error is provided, marks all open spans with
        error status before ending them.
        """
        for result in self.processed_rows:
            if isinstance(result, OperationResult) and result.otel_span is not None:
                if error:
                    self._mark_span_error(result.otel_span, error)
                result.otel_span.end()
                result.otel_span = None

    def _should_emit_message_span(self) -> bool:
        """Whether a per-message child span should be started eagerly."""
        return OTEL_MQ_ENABLED and (OTEL_MQ_MESSAGE_SPANS_ENABLED or self._is_retry)

    def _message_span_attrs(self, msg: Message, **extra) -> dict:
        """Build common span attributes for a Kafka message."""
        attrs = {
            "messaging.system": "kafka",
            "messaging.operation.name": "process",
            "messaging.destination.name": msg.topic() or "",
            "messaging.kafka.partition": msg.partition() or 0,
        }
        attrs.update(extra)
        return attrs

    def _mark_span_error(self, span, exc: Exception) -> None:
        """Record an error on a span if it's recording."""
        if span and span.is_recording():
            if self._include_message_error_details:
                span.set_status(StatusCode.ERROR, str(exc))
                span.record_exception(exc)
            else:
                span.set_status(StatusCode.ERROR)

    def _extract_producer_context(self, msg: Message) -> OtelContext | None:
        """Extract W3C trace context from Kafka message headers.

        The returned context is used as the parent for per-message spans, making
        them part of the upstream producer's trace (enabling end-to-end distributed
        tracing across services like puptoo → HBI → advisor).

        Returns None if no valid context is found in the message headers.
        """
        decoded = decode_kafka_headers(msg.headers())
        carrier = {k: v for k, v in decoded.items() if k in ("traceparent", "tracestate")}

        if not carrier:
            return None

        return otel_extract(carrier=carrier)

    def _consumer_span_kwargs(self, msg, **extra_attrs) -> dict:
        """Build common kwargs for consumer spans."""
        producer_ctx = self._producer_ctx or self._extract_producer_context(msg)
        kwargs = {"attributes": self._message_span_attrs(msg, **extra_attrs)}
        if producer_ctx is not None:
            kwargs["context"] = producer_ctx
        return kwargs

    def _create_retroactive_span(self, msg, start_ns: int, **extra_attrs):
        """Create a retroactive span that automatically enriches from threadctx.

        Unlike _message_span, retroactive spans are created after handle_message()
        has already run (or raised), so threadctx is already populated.
        Callers are responsible for calling span.end(end_time=...).
        """
        span_kwargs = self._consumer_span_kwargs(msg, **extra_attrs)
        span_kwargs["start_time"] = start_ns

        span = tracer.start_span(f"mq.process {msg.topic()}", kind=SpanKind.CONSUMER, **span_kwargs)
        self._enrich_span_from_threadctx(span)
        return span

    def _emit_slow_message_span(self, msg, start_ns: int, end_ns: int) -> None:
        """Emit a retroactive span for a message that exceeded the slow threshold."""
        if not OTEL_MQ_ENABLED:
            return
        duration_ms = (end_ns - start_ns) / 1_000_000
        if duration_ms < OTEL_MQ_SLOW_MESSAGE_MS:
            return

        extra = {"hbi.slow_message": True, "hbi.duration_ms": duration_ms}
        span = self._create_retroactive_span(msg, start_ns, **extra)
        span.end(end_time=end_ns)

    def _process_single_message_in_batch(self, msg: Message) -> None:
        """Process a single message within a batch, extracting upstream trace context.

        Extracts the producer's span context from message headers so that
        per-message spans are parented under the upstream trace (e.g. ingress).
        Flushes the message's writes under its span, unless a subclass defers them.
        """
        decoded_message = self._prepare_batch_message(msg)
        if OTEL_MQ_ENABLED:
            self._producer_ctx = self._extract_producer_context(msg)

        token, result = self._process_message_core(msg, decoded_message=decoded_message)
        try:
            self._flush_message(result)
        finally:
            if token:
                otel_context_api.detach(token)
            self._producer_ctx = None

    def _prepare_batch_message(self, msg: Message) -> dict[str, Any] | None:  # noqa: ARG002
        """Return a payload decoded before the message span, if needed by this consumer."""
        return None

    def _flush_message(self, result: OperationResult | None) -> None:  # noqa: ARG002
        """Flush one message's writes. Subclasses may defer some of them to _flush_deferred_writes()."""
        db.session.flush()

    def _flush_deferred_writes(self) -> None:
        """Write anything a subclass deferred. Called before the batch commits."""

    def _process_single_message(self, msg: Message) -> None:
        """Process a single Kafka message, conditionally emitting a child span."""
        logger.debug("Message received")
        token, _ = self._process_message_core(msg)
        if token:
            otel_context_api.detach(token)

    def _enrich_span_from_threadctx(self, span) -> None:
        """Add rh.org_id and rh.request_id to a span from thread-local storage."""
        if not span or not span.is_recording():
            return
        org_id = getattr(threadctx, "org_id", None)
        if org_id:
            span.set_attribute("rh.org_id", org_id)
        request_id = getattr(threadctx, "request_id", None)
        if request_id:
            span.set_attribute("rh.request_id", request_id)

    def _initialize_message_context(
        self, request_id: str | None, org_id: str | None = None, account_number: str | None = None
    ) -> None:
        """Set this message's identity before its DB and producer child spans."""
        initialize_thread_local_storage(request_id, org_id, account_number)
        span = trace_api.get_current_span()
        if (
            isinstance(span, ReadableSpan)
            and span.kind == SpanKind.CONSUMER
            and (span.attributes or {}).get("messaging.operation.name") == "process"
        ):
            self._enrich_span_from_threadctx(span)

    def _start_deferred_message_span(self, msg: Message):
        """Start a per-message span that will be ended later (after post_process).

        Returns (span, token) where token is used to detach the context later.
        If spans are disabled, returns (None, None) and records start_ns instead.
        """
        if not self._should_emit_message_span():
            return None, None
        span_kwargs = self._consumer_span_kwargs(msg, **{"hbi.retry": self._is_retry})
        span = tracer.start_span(f"mq.process {msg.topic()}", kind=SpanKind.CONSUMER, **span_kwargs)
        ctx = trace_api.set_span_in_context(span)
        token = otel_context_api.attach(ctx)
        return span, token

    def _process_message_core(
        self, msg: Message, *, decoded_message: dict[str, Any] | None = None
    ) -> tuple[object | None, OperationResult | None]:
        """Unified message processing with deferred span lifecycle.

        The span is started here but NOT ended — it stays open through flush/commit
        and post_process, and is ended in post_process_rows() so that its duration
        reflects the full message lifecycle for accurate metrics.

        Returns the context token, so callers can detach after flushing, and the
        message's result (None when the message failed or needed no action).
        """
        initialize_thread_local_storage(None)
        span, token = self._start_deferred_message_span(msg)
        start_ns = None if span else time.time_ns()
        try:
            payload = decoded_message if decoded_message is not None else msg.value()
            result = self.handle_message(payload, headers=msg.headers())
            self._enrich_span_from_threadctx(span)
            if isinstance(result, OperationResult):
                result.request_id = getattr(threadctx, "request_id", None)
                result.org_id = getattr(threadctx, "org_id", None)
                result.otel_context = otel_context_api.get_current()
                result.otel_span = span
            self.processed_rows.append(result)
            metrics.consumed_message_size.observe(len(str(msg).encode("utf-8")))
            self.success_metric.inc()
        except OperationalError as oe:
            self._record_processing_error(span, msg, start_ns or 0, oe)
            if span:
                self._enrich_span_from_threadctx(span)
                span.end()
            if token:
                otel_context_api.detach(token)
            # Deadlocks are retriable; let event_loop handle retry instead of exiting.
            if is_deadlock_error(oe):
                raise
            logger.error(f"Could not access DB {str(oe)}")
            sys.exit(3)
        except Exception as exc:
            self._record_processing_error(span, msg, start_ns or 0, exc)
            if span:
                self._enrich_span_from_threadctx(span)
                span.end()
            if token:
                otel_context_api.detach(token)
            self.failure_metric.inc()
            if self._include_message_error_details:
                logger.exception("Unable to process message", extra={"incoming_message": msg.value()})
            else:
                logger.error("Unable to process message", extra={"topic": msg.topic()})
        else:
            if span is None and OTEL_MQ_SLOW_MESSAGE_MS > 0:
                self._emit_slow_message_span(msg, start_ns or 0, time.time_ns())
            return token, result
        return None, None

    def _record_processing_error(self, span, msg: Message, start_ns: int, exc: Exception) -> None:
        """Record error on live span or emit retroactive error span."""
        if span is not None:
            self._mark_span_error(span, exc)
        else:
            self._emit_error_span(msg, start_ns, exc)

    def _emit_error_span(self, msg: Message, start_ns: int, exc: Exception) -> None:
        """Emit a span for a failed message when routine per-message spans are disabled."""
        if not OTEL_MQ_ENABLED:
            return
        end_ns = time.time_ns()
        span = self._create_retroactive_span(msg, start_ns, **{"hbi.error": True})
        self._mark_span_error(span, exc)
        span.end(end_time=end_ns)

    def _consume_valid_messages(self) -> list:
        messages = self.consumer.consume(
            num_messages=inventory_config().mq_db_batch_max_messages,
            timeout=inventory_config().mq_db_batch_max_seconds,
        )

        valid_messages = []
        for msg in messages:
            if msg is None:
                continue
            if msg.error():
                logger.error(f"Message received but has an error, which is {str(msg.error())}")
                self.failure_metric.inc()
            else:
                valid_messages.append(msg)

        return valid_messages

    def _process_batch(self, replay_messages: list | None = None) -> None:
        """Process a single batch of messages from Kafka.

        For host ingestion topics, no batch-level span is created because
        per-message spans (linked to the upstream producer trace) already
        capture full end-to-end latency. For non-ingestion topics, a batch
        span is emitted for operational monitoring.

        Args:
            replay_messages: Messages from a failed batch to retry without re-consuming.
                When None, a new batch is fetched from Kafka.

        Raises:
            InvalidRequestError: When the database session is in an invalid state
            StaleDataError: When trying to update data modified by another transaction
        """
        if replay_messages is not None:
            valid_messages = replay_messages
            if self._is_retry:
                logger.debug("Replaying %s messages from failed batch", len(valid_messages))
        else:
            valid_messages = self._consume_valid_messages()

        if not valid_messages:
            self._messages_pending_retry = None
            return

        self._messages_pending_retry = valid_messages

        topic = valid_messages[0].topic() or "unknown"

        if self._has_upstream_trace:
            self._run_batch(valid_messages)
        else:
            span_attrs = {
                "messaging.system": "kafka",
                "messaging.destination.name": topic,
                "messaging.operation.type": "process",
                "messaging.batch.message_count": len(valid_messages),
            }
            with tracer.start_as_current_span(
                f"{topic} process",
                kind=SpanKind.CONSUMER,
                attributes=span_attrs,
                record_exception=self._include_message_error_details,
                set_status_on_exception=self._include_message_error_details,
            ) as batch_span:
                try:
                    self._run_batch(valid_messages)
                except Exception as exc:
                    self._mark_span_error(batch_span, exc)
                    raise

    def _run_batch(self, valid_messages: list) -> None:
        """Execute the batch processing logic (message handling, DB commit, post-processing).

        Each message is flushed individually inside _process_single_message_in_batch
        so its SQL operations appear as children of its mq.process span. Writes that
        a subclass deferred are flushed before commit, because the before_commit
        outbox hook only sees rows that are already flushed.
        """
        with no_expire_on_commit(db.session):
            try:
                with (
                    db.session.no_autoflush,
                    StalenessCache(),
                    UngroupedGroupCache(),
                ):
                    for msg in valid_messages:
                        self._process_single_message_in_batch(msg)

                self._flush_deferred_writes()

                # Suppress instrumentation during commit for host-ingestion topics.
                # The before_commit event listener (outbox processing) runs SQL queries
                # (SELECT/INSERT/DELETE) that would otherwise appear as orphaned root
                # traces since per-message span contexts have already been detached.
                with suppress_instrumentation() if self._has_upstream_trace else nullcontext():
                    db.session.commit()
                committed_at_ns = time.time_ns()
            except Exception as exc:
                db.session.rollback()
                self._end_all_deferred_spans(error=exc)
                raise

            try:
                for result in self.processed_rows:
                    if not isinstance(result, OperationResult):
                        continue
                    result.committed_at_ns = committed_at_ns
                    if result.application:
                        application = result.application
                        try:
                            metrics.host_app_data_processing_success.labels(application=application).inc(
                                len(result.persisted_host_ids)
                            )
                            if result.persisted_host_ids:
                                metrics.host_app_data_last_processed_timestamp.labels(application=application).set(
                                    committed_at_ns / 1e9
                                )
                        except Exception:
                            logger.exception(
                                "Unable to record host application metrics", extra={"application": application}
                            )
                        result.record_ingestion_completion(application, "inventory_views", committed_at_ns)
                self.post_process_rows()
            finally:
                self._end_all_deferred_spans()

            # Commit Kafka offsets after successful batch processing
            if len(self.processed_rows) > 0:
                try:
                    self.consumer.commit(asynchronous=False)
                    logger.debug(f"Successfully committed offsets for {len(self.processed_rows)} messages")
                except Exception as e:
                    logger.exception(f"Failed to commit Kafka offsets: {e}")

        # Only cleared on success; on exception, event_loop reads _messages_pending_retry for retry
        self._messages_pending_retry = None

    def event_loop(self, interrupt):
        with self.flask_app.app.app_context():
            try:
                while not interrupt():
                    retry_messages = None
                    for attempt in range(1, MAX_RETRIES + 1):
                        self.processed_rows = []
                        self._is_retry = attempt > 1
                        try:
                            self._process_batch(replay_messages=retry_messages)
                            break  # Success, exit retry loop
                        except (
                            InvalidRequestError,
                            StaleDataError,
                            IntegrityError,
                            UniqueViolation,
                            OperationalError,
                        ) as e:
                            """Handle database session errors with retry logic.
                            InvalidRequestError includes PendingRollbackError which occurs when the session
                            is in an invalid state. StaleDataError occurs when trying to update data that
                            has been modified by another transaction. IntegrityError and UniqueViolation can
                            occur when a unique constraint is violated. OperationalError is only retried when
                            it wraps a PostgreSQL deadlock (DeadlockDetected); other operational errors are
                            re-raised so the process can restart.
                            Note: _process_batch already calls rollback() when an exception occurs.
                            """
                            if isinstance(e, OperationalError) and not is_deadlock_error(e):
                                raise

                            retry_messages = self._messages_pending_retry
                            self.failure_metric.inc()

                            if attempt < MAX_RETRIES:
                                logger.warning(
                                    "Database session error during batch processing"
                                    f"(attempt {attempt}/{MAX_RETRIES}), retrying",
                                    exc_info=e,
                                )
                            else:
                                logger.exception(
                                    "Database session error during batch processing failed after"
                                    f"{MAX_RETRIES} attempts, continuing with next batch",
                                    exc_info=e,
                                )
                                # Offsets were not committed; Kafka will redeliver on rebalance/restart.
                                retry_messages = None
            finally:
                db.session.close()


class WorkspaceMessageConsumer(HBIMessageConsumerBase):
    @metrics.ingress_message_handler_time.time()
    @override
    def handle_message(
        self, message: str | bytes | dict[str, Any], headers: list[tuple[str, bytes]] | None = None
    ) -> OperationResult | None:
        payload_schema = parse_operation_message(message, DebeziumEnvelopeSchema)
        validated_operation_msg = parse_operation_message(payload_schema["payload"], WorkspaceOperationSchema)
        org_id = validated_operation_msg["org_id"]
        operation = validated_operation_msg["operation"]
        workspace = validated_operation_msg["workspace"]
        self._initialize_message_context(None, org_id=org_id)
        identity = create_mock_identity_with_org_id(org_id)
        identity.account_number = validated_operation_msg["account_number"]
        logger.info(f"Received {operation} message for workspace ID {workspace['id']}")

        if operation == "create":
            try:
                with db.session.begin_nested():
                    group = group_repository.add_group(
                        group_name=workspace["name"],
                        org_id=org_id,
                        account=identity.account_number,
                        group_id=workspace["id"],
                        ungrouped=(validated_operation_msg["workspace"]["type"] == "ungrouped-hosts"),
                        created_on=workspace.get("created"),
                        modified_on=workspace.get("modified"),
                    )
                return OperationResult(
                    group,
                    None,
                    None,
                    EventType.created,
                    partial(log_create_group_via_mq, logger, workspace["id"]),
                )

            except IntegrityError, UniqueViolation:
                logger.warning(f"Group with ID {workspace['id']} already exists; skipping creation")
                return None

        elif operation == "update":
            group_to_update = group_repository.get_group_by_id_from_db(str(workspace["id"]), org_id)
            if group_to_update is None:
                logger.warning(
                    f"Group with ID {workspace['id']} not found for update; "
                    "it may have been deleted by a concurrent operation. Skipping update."
                )
                return None
            group_repository.patch_group(
                group=group_to_update,
                patch_data=workspace,
                identity=identity,
                event_producer=self.event_producer,
            )
            return OperationResult(
                None,
                None,
                None,
                EventType.updated,
                partial(log_update_group_via_mq, logger, workspace["id"]),
            )

        elif operation == "delete":
            num_deleted = group_repository.delete_group_list(
                group_id_list=[str(workspace["id"])],
                identity=identity,
                event_producer=self.event_producer,
            )
            return OperationResult(
                None,
                None,
                None,
                EventType.delete,
                partial(log_delete_groups_via_mq, logger, num_deleted, str(workspace["id"])),
            )
        else:
            raise ValidationError("Operation must be 'create', 'update', or 'delete'.")

    @override
    def post_process_rows(self) -> None:
        # Note: Commit happens in event_loop before this is called
        for processed_row in self.processed_rows:
            # Invoke OperationResult success logger for each processed row
            if isinstance(processed_row, OperationResult) and callable(processed_row.success_logger):
                processed_row.success_logger()

            # PG Notify for each processed workspace
            if isinstance(processed_row, OperationResult) and processed_row.event_type and processed_row.row:
                _pg_notify_workspace(processed_row.event_type.name, str(processed_row.row.id))


class HostMessageConsumer(HBIMessageConsumerBase):
    _has_upstream_trace = True

    @metrics.ingress_message_handler_time.time()
    @override
    def handle_message(
        self, message: str | bytes | dict[str, Any], headers: list[tuple[str, bytes]] | None = None
    ) -> OperationResult:
        validated_operation_msg = parse_operation_message(message, HostOperationSchema)
        platform_metadata = validated_operation_msg.get("platform_metadata", {})

        request_id = platform_metadata.get("request_id")
        host_data = validated_operation_msg["data"]
        self._initialize_message_context(request_id, org_id=host_data.get("org_id"))

        payload_tracker = get_payload_tracker(request_id=request_id)

        with PayloadTrackerContext(
            payload_tracker, received_status_message="message received", current_operation="handle_message"
        ):
            try:
                host = host_data
                if host.get("reporter") in ["rhsm-conduit", "rhsm-system-profile-bridge"] and get_flag_value(
                    FLAG_INVENTORY_REJECT_RHSM_PAYLOADS, host["org_id"]
                ):
                    raise ValidationException(
                        """
                        RHSM payloads are not currently allowed,
                        as the hbi.api.reject-rhsm-payloads feature flag is enabled.
                        """
                    )
                host_row, operation_result, identity, success_logger = self.process_message(
                    host, platform_metadata, validated_operation_msg.get("operation_args", {})
                )
                event_type = operation_results_to_event_type(operation_result)

                staleness_obj = get_staleness_obj(identity.org_id)
                result = OperationResult(
                    host_row,
                    platform_metadata,
                    staleness_obj,
                    event_type,
                    success_logger,
                )
                result.staleness_org_generation = get_org_cache_generation(identity.org_id)
                result.persisted_host_ids = [host_row.id]
                return result

            except ValidationException as ve:
                logger.error(
                    "Validation error while adding or updating host: %s",
                    ve,
                    extra={"host": {"reporter": host.get("reporter")}},
                )
                send_notification(
                    self.notification_event_producer,
                    notification_type=NotificationType.validation_error,
                    host=host,
                    detail=str(ve.detail),
                )
                raise
            except InventoryException as ie:
                send_notification(
                    self.notification_event_producer,
                    notification_type=NotificationType.validation_error,
                    host=host,
                    detail=str(ie.detail),
                )
                raise

    @override
    def post_process_rows(self) -> None:
        # Note: Commit happens in event_loop before this is called
        if len(self.processed_rows) > 0:
            write_message_batch(self.event_producer, self.notification_event_producer, self.processed_rows)


class _PendingHostCreates:
    """New hosts held outside the session until they are inserted together."""

    def __init__(self) -> None:
        self.rows: list[Any] = []
        self.keys: set[tuple[str, str, str]] = set()
        self.count = 0


class IngressMessageConsumer(HostMessageConsumer):
    # None when batching is off (single-message batches and retries).
    _pending_creates: _PendingHostCreates | None = None

    @override
    def _run_batch(self, valid_messages: list) -> None:
        if len(valid_messages) > 1 and not self._is_retry:
            self._pending_creates = _PendingHostCreates()
        try:
            super()._run_batch(valid_messages)
        finally:
            self._pending_creates = None

    @override
    def _prepare_batch_message(self, msg: Message) -> dict[str, Any] | None:
        pending = self._pending_creates
        if pending is None or not pending.count:
            return None

        decoded = self._decode_message(msg)
        keys = self._message_lookup_keys(decoded)
        if keys is None or keys & pending.keys:
            # Insert pending creates between messages so dedup can query them
            # and a failed INSERT is attributed to the batch.
            self._flush_deferred_writes()
        return decoded

    @staticmethod
    def _decode_message(msg: Message) -> dict[str, Any] | None:
        try:
            decoded = json.loads(msg.value())
        except ValueError, TypeError, RecursionError:
            return None
        return decoded if isinstance(decoded, dict) else None

    @classmethod
    def _message_lookup_keys(cls, decoded: dict[str, Any] | None) -> set[tuple[str, str, str]] | None:
        """Return an incoming message's dedup keys, or None when they can't be read."""
        if decoded is None:
            return None
        try:
            host_data = _sanitize_json_keys_for_postgres(decoded).get("data")
            if not isinstance(host_data, dict):
                return None
            # Normalize field names and dedup values without traversing the system profile.
            fields = _sanitize_json_keys_for_postgres(host_data)
            org_id = fields.get("org_id")
            facts = {fact: fields[fact] for fact in ID_FACTS if fields.get(fact)}
            if not isinstance(org_id, str) or any(not isinstance(value, str) for value in facts.values()):
                return None
            sanitized = _sanitize_json_object_for_postgres(facts)
            return cls._lookup_keys(_sanitize_json_object_for_postgres(org_id), normalize_canonical_facts(sanitized))
        except ValueError:
            return None

    @classmethod
    def _host_lookup_keys(cls, host: Host) -> set[tuple[str, str, str]]:
        # A pending host has no insights_id until its INSERT applies the default,
        # and dedup can match that stored default.
        facts = {fact: getattr(host, fact) for fact in ID_FACTS}
        facts["insights_id"] = host.insights_id or DEFAULT_INSIGHTS_ID
        return cls._lookup_keys(host.org_id, facts)

    @staticmethod
    def _lookup_keys(org_id: str, facts: dict[str, Any]) -> set[tuple[str, str, str]]:
        """Return the facts dedup can match on, normalized the way PostgreSQL compares them."""
        keys = set()
        for fact in ID_FACTS:
            if not (value := facts.get(fact)):
                continue
            normalized = UUID(str(value)).hex if fact == "insights_id" else str(value)
            keys.add((org_id, fact, normalized))
        return keys

    @override
    def _flush_deferred_writes(self) -> None:
        pending = self._pending_creates
        if pending is None or not pending.count:
            return
        db.session.add_all(pending.rows)
        # These INSERTs belong to several messages and run between their spans,
        # so keep them out of the traces, as the batch commit does.
        with suppress_instrumentation(), metrics.ingress_batched_host_insert_time.time():
            db.session.flush()
        metrics.ingress_batched_host_insert_size.observe(pending.count)
        pending.rows.clear()
        pending.keys.clear()
        pending.count = 0

    @override
    def _flush_message(self, result: OperationResult | None) -> None:
        pending = self._pending_creates
        if (
            pending is not None
            and isinstance(result, OperationResult)
            and result.event_type is EventType.created
            and isinstance(result.row, Host)
        ):
            # Hold the new host's rows outside the session, so a flush in a later message's
            # handler (e.g. creating an ungrouped workspace) can't write them.
            host = result.row
            host_rows = (host, host.static_system_profile, host.dynamic_system_profile)
            new_rows = [
                row
                for row in db.session.new
                if row in host_rows
                or (isinstance(row, HostGroupAssoc) and row.host_id == host.id and row.org_id == host.org_id)
            ]
            for row in new_rows:
                if row in db.session:  # Expunging a host also expunges its system profiles
                    db.session.expunge(row)
            pending.rows.extend(new_rows)
            pending.keys |= self._host_lookup_keys(result.row)
            pending.count += 1
        super()._flush_message(result)

    @override
    def process_message(
        self,
        host_data: dict[str, Any],
        platform_metadata: dict[str, Any],
        operation_args: dict[str, Any] | None = None,
    ) -> tuple[Host, host_repository.AddHostResult, Identity, Callable]:
        """
        Returned values from this method are:
        - host_row: the host that was added or updated
        - add_result: the result of the add operation (created or updated)
        - identity: the currently used identity
        - success_logger: a callable that takes a host and logs the current MQ operation
        """
        if operation_args is None:
            operation_args = {}

        sp_fields_to_log = extract_host_dict_sp_to_log(host_data)
        try:
            try:
                identity = _get_identity(host_data, platform_metadata)
            except ValidationException, ValueError, KeyError, TypeError, AttributeError:
                # SEC-MON-REQ-1 EOI-7: rejected message identity is not a verified actor.
                with guard_audit_logging():
                    log_audit_event(
                        action="AUTHENTICATE",
                        resource_type="host_ingestion",
                        outcome="failure",
                        context=capture_audit_context(request_id=getattr(threadctx, "request_id", None)),
                        reason="invalid_credentials",
                    )
                raise
            input_host = deserialize_host(host_data)

            # New hosts don't have an id, so create one
            input_host.id = uuid.uuid4() if input_host.id is None else input_host.id

            # Validate payload's owner_id against identity CN
            if identity.identity_type == IdentityType.SYSTEM:
                try:
                    _validate_payload_owner_id(input_host, identity)
                except ValidationException:
                    # SEC-MON-REQ-1 EOI-8: only an originating identity identifies the caller.
                    with guard_audit_logging():
                        request_id = getattr(threadctx, "request_id", None)
                        if platform_metadata and "b64_identity" in platform_metadata:
                            audit_context = capture_audit_context(identity, request_id=request_id)
                        else:
                            audit_context = capture_audit_context(
                                system_actor="ingress-consumer", org_id=identity.org_id, request_id=request_id
                            )
                        log_audit_event(
                            action="INGEST",
                            resource_type="host",
                            outcome="failure",
                            context=audit_context,
                            reason="owner_mismatch",
                        )
                    raise

            log_add_host_attempt(logger, input_host, sp_fields_to_log, identity)
            processed_hosts = [result.row for result in self.processed_rows if result is not None]
            host_row, add_result = host_repository.add_host(
                input_host, identity, operation_args=operation_args, existing_hosts=processed_hosts
            )

            # Set owner_id on the persisted host
            if identity.identity_type == IdentityType.SYSTEM:
                _set_owner(host_row, identity)

            success_logger = partial(log_add_update_host_succeeded, logger, add_result, sp_fields_to_log)

            return host_row, add_result, identity, success_logger
        except ValidationException:
            metrics.add_host_failure.labels("ValidationException", host_data.get("reporter", "null")).inc()
            raise
        except OutboxSaveException as ose:
            log_add_host_failure(logger, str(ose.detail), host_data, sp_fields_to_log)
            raise
        except InventoryException as ie:
            log_add_host_failure(logger, str(ie.detail), host_data, sp_fields_to_log)
            raise
        except OperationalError as oe:
            log_db_access_failure(logger, f"Could not access DB {str(oe)}", host_data)
            raise oe
        except TimeoutError:
            logger.error(
                "Timed out waiting for RBAC workspace creation while adding host",
                extra={"host": host_data, "system_profile": sp_fields_to_log},
            )
            metrics.add_host_failure.labels("TimeoutError", host_data.get("reporter", "null")).inc()
            raise
        except Exception:
            logger.exception("Error while adding host", extra={"host": host_data, "system_profile": sp_fields_to_log})
            metrics.add_host_failure.labels("Exception", host_data.get("reporter", "null")).inc()
            raise


class SystemProfileMessageConsumer(HostMessageConsumer):
    # Overrides parent: system-profile updates come from rhsm-conduit directly, not from ingress
    _has_upstream_trace = False

    @override
    def process_message(
        self,
        host_data: dict[str, Any],
        platform_metadata: dict[str, Any],  # noqa: ARG002, required by process_message
        operation_args: dict[str, Any] | None = None,
    ) -> tuple[Host, host_repository.AddHostResult, Identity, Callable]:
        """
        Returned values from this method are:
        - output_host: the host that was updated
        - update_result: the result of the 'update_system_profile' operation (AddHostResult.updated)
        - identity: the currently used identity
        - success_logger: a callable that takes a host and logs the current MQ operation
        """
        if operation_args is None:
            operation_args = {}

        sp_fields_to_log = extract_host_dict_sp_to_log(host_data)

        try:
            input_host = deserialize_host(host_data, schema=LimitedHostSchema)
            input_host.id = host_data.get("id")
            identity = create_mock_identity_with_org_id(input_host.org_id)
            output_host, update_result = host_repository.update_system_profile(input_host, identity)
            success_logger = partial(log_update_system_profile_success, logger, sp_fields_to_log)
            return output_host, update_result, identity, success_logger
        except ValidationException:
            metrics.update_system_profile_failure.labels("ValidationException").inc()
            raise
        except InventoryException:
            log_update_system_profile_failure(logger, host_data, sp_fields_to_log)
            raise
        except OperationalError as oe:
            log_db_access_failure(logger, f"Could not access DB {str(oe)}", host_data)
            raise oe
        except Exception:
            logger.exception(
                "Error while updating host system profile",
                extra={"host": host_data, "system_profile": sp_fields_to_log},
            )
            metrics.update_system_profile_failure.labels("Exception").inc()
            raise


class HostAppMessageConsumer(HBIMessageConsumerBase):
    """Consumer for host application data from downstream services (Advisor, Vulnerability, Patch, etc.)."""

    _has_upstream_trace = True

    # Mapping of application names to their corresponding model and schema classes
    APPLICATION_MAP = {
        ConsumerApplication.ADVISOR: (host_app_data.HostAppDataAdvisor, model_schemas.AdvisorDataSchema),
        ConsumerApplication.VULNERABILITY: (
            host_app_data.HostAppDataVulnerability,
            model_schemas.VulnerabilityDataSchema,
        ),
        ConsumerApplication.PATCH: (host_app_data.HostAppDataPatch, model_schemas.PatchDataSchema),
        ConsumerApplication.REMEDIATIONS: (
            host_app_data.HostAppDataRemediations,
            model_schemas.RemediationsDataSchema,
        ),
        ConsumerApplication.COMPLIANCE: (host_app_data.HostAppDataCompliance, model_schemas.ComplianceDataSchema),
        ConsumerApplication.MALWARE: (host_app_data.HostAppDataMalware, model_schemas.MalwareDataSchema),
    }

    @metrics.host_app_message_handler_time.time()
    @override
    def handle_message(
        self, message: str | bytes | dict[str, Any], headers: list[tuple[str, bytes]] | None = None
    ) -> OperationResult:
        application_str, request_id = self._extract_headers(headers)

        if not application_str:
            logger.error("Missing 'application' in Kafka message headers")
            metrics.host_app_data_failure.labels(application="unknown", reason="missing_application_header").inc()
            raise ValidationException("Missing 'application' field in Kafka message headers")

        # Convert string to enum with validation
        try:
            application = ConsumerApplication(application_str)
        except ValueError as e:
            logger.error(f"Unknown application: {application_str}")
            metrics.host_app_data_failure.labels(application=application_str, reason="unknown_application").inc()
            raise ValidationException(str(e)) from e

        validated_msg = parse_operation_message(
            message,
            HostAppOperationSchema,
            parsing_time_metric=metrics.host_app_data_message_parsing_time,
            parsing_failure_metric=metrics.host_app_data_failure,
            application=application,
        )

        self._initialize_message_context(request_id, org_id=validated_msg.get("org_id"))
        result = self.process_message(application, validated_msg)
        result.application = application.value
        return result

    @override
    def process_message(self, application: ConsumerApplication, validated_msg: dict[str, Any]) -> OperationResult:
        org_id = validated_msg["org_id"]
        timestamp = validated_msg["timestamp"]
        hosts = validated_msg["hosts"]

        logger.info(
            f"Processing host app data message from {application}",
            extra={"application": application, "org_id": org_id, "host_count": len(hosts)},
        )

        model_class, schema_class = self._get_app_classes(application)
        valid_hosts_list = self._validate_and_prepare_hosts(hosts, schema_class, application, org_id, timestamp)

        if not valid_hosts_list:
            logger.warning(f"No valid hosts to process for application {application}")
            return OperationResult(
                None,
                None,
                None,
                None,
                partial(log_host_app_data_upsert_via_mq, logger, application, org_id, []),
            )

        persisted_ids = self._upsert_hosts(model_class, application, org_id, valid_hosts_list)

        host_ids = [str(host_id) for host_id in persisted_ids]
        result = OperationResult(
            None,
            None,
            None,
            None,
            partial(log_host_app_data_upsert_via_mq, logger, application, org_id, host_ids),
        )
        result.persisted_host_ids = persisted_ids
        return result

    def _extract_headers(self, headers: list[tuple[str, bytes]] | None = None) -> tuple[str | None, str | None]:
        decoded = decode_kafka_headers(headers)
        return decoded.get("application"), decoded.get("request_id")

    def _get_app_classes(self, application: ConsumerApplication) -> tuple[type, type]:
        """Get the model and schema classes for a given application.

        Args:
            application: ConsumerApplication enum value

        Returns:
            Tuple of (model_class, schema_class)
        """
        return self.APPLICATION_MAP[application]

    def _validate_and_prepare_hosts(
        self,
        hosts: list[dict],
        schema_class: type,
        application: ConsumerApplication,
        org_id: str,
        timestamp: datetime,
    ) -> list[dict]:
        valid_hosts_list = []

        for host_item in hosts:
            host_id = host_item["id"]
            host_data = host_item["data"]

            try:
                validated_data = schema_class().load(host_data)
            except ValidationError as e:
                logger.error(
                    f"Data validation error for host {host_id} from {application}",
                    extra={"host_id": host_id, "application": application, "errors": e.messages},
                )
                metrics.host_app_data_failure.labels(application=application, reason="invalid_host_data").inc()
                continue
            except Exception as e:
                logger.exception(
                    f"Unexpected error validating data for host {host_id} from {application}",
                    extra={"host_id": host_id, "application": application, "error": str(e)},
                )
                metrics.host_app_data_failure.labels(
                    application=application, reason="unexpected_data_validation_error"
                ).inc()
                continue

            # Prepare row for upsert
            row_data = {
                "org_id": org_id,
                "host_id": host_id,
                "last_updated": timestamp,
                **validated_data,
            }
            valid_hosts_list.append(row_data)

            logger.info(
                "Validated host app data for %s",
                application,
                extra={
                    "application": str(application),
                    "org_id": org_id,
                    "host_id": str(host_id),
                    "validated_data": validated_data,
                },
            )

        return valid_hosts_list

    def _upsert_hosts(
        self, model_class: type, application: ConsumerApplication, org_id: str, hosts_data: list[dict]
    ) -> list:
        try:
            persisted_ids = host_app_repository.upsert_host_app_data(
                model_class=model_class,
                application=application,
                org_id=org_id,
                hosts_data=hosts_data,
            )

            return persisted_ids
        except OperationalError as e:
            logger.exception(
                f"Database operational error while upserting host app data for {application}",
                extra={"application": application, "org_id": org_id, "error": str(e)},
            )
            metrics.host_app_data_failure.labels(application=application, reason="db_operational_error").inc()
            raise
        except IntegrityError as e:
            logger.exception(
                f"Database integrity error while upserting host app data for {application}",
                extra={"application": application, "org_id": org_id, "error": str(e)},
            )
            metrics.host_app_data_failure.labels(application=application, reason="db_integrity_error").inc()
            raise
        except Exception as e:
            logger.exception(
                f"Unexpected error while upserting host app data for {application}",
                extra={"application": application, "org_id": org_id, "error": str(e)},
            )
            metrics.host_app_data_failure.labels(application=application, reason="unexpected_error").inc()
            raise

    @override
    def post_process_rows(self) -> None:
        """Process the results after batch commit - call success loggers."""
        for processed_row in self.processed_rows:
            if isinstance(processed_row, OperationResult) and callable(processed_row.success_logger):
                processed_row.success_logger()


def _pg_notify_workspace(operation: str, id: str):
    # Use a separate psycopg2 connection (not from the SQLAlchemy pool) so we don't
    # contaminate the session's connection with ISOLATION_LEVEL_AUTOCOMMIT.
    channel = workspace_channel(operation)
    raw_conn = raw_db_connection()
    try:
        raw_conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
        cursor = raw_conn.cursor()
        pg_notify(cursor, channel, str(id))
        logger.debug(f"DB notification '{channel}' sent for workspace: {id}")
        cursor.close()
    finally:
        raw_conn.close()


# input is a base64 encoded utf-8 string. b64decode returns bytes, which
# again needs decoding using ascii to get human readable dictionary
def _decode_id(encoded_id):
    id = base64.b64decode(encoded_id)
    decoded_id = json.loads(id)
    return decoded_id.get("identity")


# receives an uuid string w/o dashes and outputs an uuid string with dashes
def _formatted_uuid(uuid_string):
    return str(UUID(uuid_string))


def _get_identity(host, metadata) -> Identity:
    # rhsm reporter does not provide identity.  Set identity type to system for access the host in future.
    identity_dict: dict[str, Any]
    if metadata and "b64_identity" in metadata:
        identity_dict = _decode_id(metadata["b64_identity"])
    else:
        reporter = host.get("reporter")
        if (reporter == "rhsm-conduit" or reporter == "rhsm-system-profile-bridge") and host.get(
            "subscription_manager_id"
        ):
            identity_dict = deepcopy(SYSTEM_IDENTITY)
            if "account" in host:
                identity_dict["account_number"] = host["account"]
            identity_dict["org_id"] = host.get("org_id")
            identity_dict["system"]["cn"] = _formatted_uuid(host.get("subscription_manager_id"))
        elif metadata:
            raise ValidationException(
                "When identity is not provided, reporter MUST be rhsm-conduit or rhsm-system-profile-bridge,"
                " with a subscription_manager_id.\n"
                f"Host Data: {host}"
            )
        else:
            raise ValidationException("platform_metadata is mandatory")

    if not host.get("org_id"):
        raise ValidationException("org_id must be provided")
    elif host.get("org_id") != identity_dict["org_id"]:
        raise ValidationException("The org_id in the identity does not match the org_id in the host.")
    try:
        identity = Identity(identity_dict)
    except ValueError as e:
        raise ValidationException(str(e)) from e
    return identity


# Validate that if the payload includes owner_id, it matches the identity's CN
def _validate_payload_owner_id(input_host: Host, identity: Identity) -> None:
    """
    Validates owner_id from the payload against the identity's CN.
    Only raises if the payload explicitly includes an owner_id that doesn't match.
    """
    cn = identity.system.get("cn")

    # Check if the payload included an owner_id (via static_system_profile)
    if input_host.static_system_profile and input_host.static_system_profile.owner_id:
        payload_owner_id = str(input_host.static_system_profile.owner_id)
        if payload_owner_id != cn:
            raise ValidationException("The owner in host does not match the owner in identity")


# Ensure the persisted host has owner_id set
def _set_owner(host: Host, identity: Identity) -> None:
    """
    Sets owner_id on the persisted host based on identity and reporter logic.
    Called after add_host to ensure the host has an owner_id.
    """
    cn = identity.system.get("cn")

    if host.static_system_profile is None:
        host.static_system_profile = HostStaticSystemProfile(org_id=host.org_id, host_id=host.id, owner_id=cn)
    else:
        # Determine the owner_id based on reporter
        reporter = host.reporter
        if reporter in ["rhsm-conduit", "rhsm-system-profile-bridge"] and host.subscription_manager_id:
            owner_id = _formatted_uuid(host.subscription_manager_id)
        else:
            owner_id = cn
        if profile_value_changed(host.static_system_profile.owner_id, owner_id):
            host.static_system_profile.owner_id = owner_id


# Due to RHCLOUD-3610 we're receiving messages with invalid unicode code points (invalid surrogate pairs)
# Python pretty much ignores that but it is not possible to store such strings in the database (db INSERTS blow up)
# Additionally, PostgreSQL does not allow NULL bytes (0x00) in text fields, so we need to sanitize those as well.
# This function validates and sanitizes JSON objects for database storage
def _sanitize_json_object_for_postgres(json_object):
    object_type = type(json_object)
    if object_type is str:
        # Validate UTF-8 encoding (raises UnicodeEncodeError for invalid surrogate pairs)
        json_object.encode()
        # Strip NULL bytes and log if any were found
        if "\x00" in json_object:
            sanitized = json_object.replace("\x00", "")
            logger.warning(
                "NULL byte(s) found in string field and removed",
                extra={
                    "original_length": len(json_object),
                    "sanitized_length": len(sanitized),
                },
            )
            return sanitized
        return json_object
    elif object_type is dict:
        return {
            _sanitize_json_object_for_postgres(key): _sanitize_json_object_for_postgres(value)
            for key, value in json_object.items()
        }
    elif object_type is list:
        return [_sanitize_json_object_for_postgres(item) for item in json_object]
    else:
        return json_object


def _sanitize_json_keys_for_postgres(data: dict[str, Any]) -> dict[str, Any]:
    return {_sanitize_json_object_for_postgres(key): value for key, value in data.items()}


def _inc_parsing_failure(parsing_failure_metric, reason, application=None):
    if application:
        parsing_failure_metric.labels(application=application, reason=reason).inc()
    else:
        parsing_failure_metric.labels(reason).inc()


def parse_operation_message(
    message: str | bytes | dict[str, Any],
    schema: type[Schema],
    parsing_time_metric=metrics.ingress_message_parsing_time,
    parsing_failure_metric=metrics.ingress_message_parsing_failure,
    application: str | None = None,
):
    """
    Parse and validate an operation message.

    Args:
        message: The message to parse (JSON string or bytes, or JSON the caller already decoded)
        schema: The Marshmallow schema to validate against
        parsing_time_metric: Optional Summary metric for timing (default: ingress_message_parsing_time)
        parsing_failure_metric: Optional Counter metric for failures (default: ingress_message_parsing_failure)
        application: Optional application name to include in failure metric labels

    Returns:
        Parsed and validated operation dictionary
    """
    with parsing_time_metric.time():
        parsed_message = message if isinstance(message, dict) else common_message_parser(message)

        try:
            parsed_message = _sanitize_json_object_for_postgres(parsed_message)
        except UnicodeEncodeError:
            logger.exception(
                "Invalid Unicode sequence in message from message queue", extra={"incoming_message": message}
            )
            _inc_parsing_failure(parsing_failure_metric, "invalid", application)
            raise

        try:
            parsed_operation = schema().load(parsed_message)
        except ValidationError as e:
            logger.error(
                "Input validation error while parsing operation message:%s", e, extra={"operation": parsed_message}
            )  # logger.error is used to avoid printing out the same traceback twice
            _inc_parsing_failure(parsing_failure_metric, "invalid", application)
            raise
        except Exception:
            logger.exception("Error parsing operation message", extra={"operation": parsed_message})
            _inc_parsing_failure(parsing_failure_metric, "error", application)
            raise

        return parsed_operation


def sync_event_message(message, session, event_producer):
    if message["type"] != EventType.delete.name:
        host_id = message["host"]["id"]
        query = session.query(Host).filter((Host.org_id == message["host"]["org_id"]) & (Host.id == UUID(host_id)))
        # If the host doesn't exist in the DB, produce a Delete event.
        if not query.count():
            host = deserialize_host({k: v for k, v in message["host"].items() if v}, schema=LimitedHostSchema)
            host.id = host_id
            event, headers = build_event_and_headers(
                EventType.delete,
                host,
                reporter=message["host"].get("reporter"),
            )
            # add back "wait=True", if needed.
            event_producer.write_event(event, host.id, headers, wait=True)

    return


def write_delete_event_message(
    event_producer: EventProducer, result: OperationResult, initiated_by_frontend: bool, *, log_success: bool = True
):
    event, headers = build_event_and_headers(
        EventType.delete,
        result.row,
        platform_metadata=result.platform_metadata,
        initiated_by_frontend=initiated_by_frontend,
    )
    event_producer.write_event(event, str(result.row.id), headers, wait=True)
    insights_id = serialize_uuid(result.row.insights_id)
    owner_id = serialize_uuid(result.row.static_system_profile.owner_id) if result.row.static_system_profile else None
    if insights_id and owner_id:
        delete_cached_system_keys(insights_id=insights_id, org_id=result.row.org_id, owner_id=owner_id)
    if log_success:
        result.success_logger()


def system_cache_has_multiple_hosts(org_id: str, insights_id: str, owner_id: str) -> bool:
    """Return whether more than one visible host shares this insights ID and owner.

    The lookup runs in a savepoint so a database error does not abort the caller's transaction.
    """
    try:
        with db.session.begin_nested():
            return insights_id_owner_has_multiple_hosts(org_id, insights_id, owner_id)
    except Exception:
        logger.exception("Failed to check for hosts sharing an insights ID")
        return False


def cache_ingested_system(
    output_host: dict,
    insights_id: str | None,
    *,
    created: bool,
    groups: list,
    staleness_org_generation: int | None = None,
) -> None:
    """Refresh the system-client cache for one ingested host.

    The cache stores a single host per insights ID and owner. When more than one
    visible host shares that pair, drop the entry instead of writing the host
    that was just ingested. Missing insights ID or owner is skipped so this never
    falls through to a Redis scan.

    ``staleness_org_generation`` is the org-level generation counter captured at
    the time the staleness snapshot was taken for serialization. If a staleness
    change incremented the counter between serialization and this cache write,
    or if the initial generation could not be determined (None), we skip the
    write to avoid storing stale timestamps under the new key.
    """
    org_id = output_host.get("org_id")
    owner_id = (output_host.get("system_profile") or {}).get("owner_id")
    if not (owner_id and insights_id and insights_id != DEFAULT_INSIGHTS_ID and org_id):
        return

    multiple_hosts = system_cache_has_multiple_hosts(org_id, insights_id, owner_id)
    created_with_shared_insights_id = created and get_flag_value(FLAG_HBI_DEDUP_IGNORE_INSIGHTS_ID, org_id)
    if multiple_hosts or created_with_shared_insights_id:
        # Pass owner_id so this increments one generation counter.
        delete_cached_system_keys(insights_id=insights_id, org_id=org_id, owner_id=owner_id)

    generations = get_system_cache_generations(insights_id, org_id, owner_id)
    if generations is None:
        # Redis error — skip the cache write rather than risk stale data.
        return

    generation, org_generation = generations

    system_key = make_system_cache_key(
        insights_id, org_id, owner_id, generation=generation, org_generation=org_generation
    )
    if multiple_hosts:
        delete_cached_system(system_key)
        return

    # If the org generation moved since the staleness snapshot was captured,
    # the serialized host may contain outdated timestamps — skip the write.
    # Using != so that a None snapshot (failed initial read) also skips.
    if staleness_org_generation != org_generation:
        logger.info(
            "Skipping cache write: org generation mismatch (snapshot=%s, current=%s)",
            staleness_org_generation,
            org_generation,
        )
        return

    if "tags" in output_host:
        del output_host["tags"]
    if "system_profile" in output_host:
        del output_host["system_profile"]
    output_host["groups"] = groups
    set_cached_system(system_key, output_host)


def write_add_update_event_message(
    event_producer: EventProducer, notification_event_producer: EventProducer, result: OperationResult
):
    if result.event_type is None or result.platform_metadata is None:
        # This should never happen, but OperationResult allows None values for these fields.
        logger.error("Invalid operation result. Event type and platform metadata must be provided.")
        raise ValueError("Event type and platform metadata must be provided.")

    # The request ID in the headers is fetched from threadctx.request_id
    request_id = result.platform_metadata.get("request_id")
    initialize_thread_local_storage(request_id, result.row.org_id, result.row.account)
    payload_tracker = get_payload_tracker(request_id=request_id)

    with PayloadTrackerProcessingContext(
        payload_tracker,
        processing_status_message="host operation complete",
        current_operation="write_message_batch",
        inventory_id=result.row.id,
    ) as tracker_ctx:
        staleness = result.staleness_object or get_staleness_obj(result.row.org_id)
        # Use the org generation captured when the staleness object was loaded,
        # so we can detect staleness changes that happen between then and the cache write.
        staleness_org_generation = result.staleness_org_generation
        output_host = serialize_host(result.row, staleness)
        event, headers = build_event_and_headers(
            result.event_type,
            result.row,
            serialized_host=output_host,
            reporter=output_host.get("reporter"),
            platform_metadata=result.platform_metadata,
        )

        if not host_exists(result.row.id, org_id=result.row.org_id, session=db.session):
            logger.warning(f"Skipping event for host {result.row.id}: host no longer exists")
            tracker_ctx._success_status_msg = "skipped – host deleted before event production"
            return

        published = event_producer.write_event(event, str(result.row.id), headers, wait=True)
        if published is True:
            result.record_ingestion_completion("hbi", "processing", time.time_ns())

        if result.event_type.name == HOST_EVENT_TYPE_CREATED:
            # Notifications are expected to omit null canonical facts
            remove_null_canonical_facts(output_host)
            send_notification(
                notification_event_producer,
                notification_type=NotificationType.new_system_registered,
                host=output_host,
            )
        result.success_logger(output_host)

        try:
            cache_ingested_system(
                output_host,
                serialize_uuid(result.row.insights_id),
                created=result.event_type.name == HOST_EVENT_TYPE_CREATED,
                groups=result.row.groups or [],
                staleness_org_generation=staleness_org_generation,
            )
        except Exception:
            logger.exception("Error during set cache")


def write_message_batch(
    event_producer: EventProducer,
    notification_event_producer: EventProducer,
    processed_rows: list[OperationResult | None],
):
    for result in processed_rows:
        if result is not None:
            try:
                with use_otel_context(result.otel_context):
                    write_add_update_event_message(event_producer, notification_event_producer, result)
            except Exception as exc:
                metrics.ingress_message_handler_failure.inc()
                logger.exception("Error while producing message", exc_info=exc)


def initialize_thread_local_storage(
    request_id: str | None, org_id: str | None = None, account_number: str | None = None
):
    threadctx.request_id = request_id
    threadctx.org_id = org_id
    threadctx.account_number = account_number
