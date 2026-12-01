"""Tests for MQ per-message span controls (OTEL_MQ_MESSAGE_SPANS_ENABLED / OTEL_MQ_SLOW_MESSAGE_MS)."""

import contextlib
import importlib
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from psycopg2.errors import DeadlockDetected
from sqlalchemy.exc import OperationalError

from app.queue.host_mq import HBIMessageConsumerBase
from app.queue.host_mq import OperationResult
from tests.helpers.mq_utils import FakeMessage


def _deadlock_operational_error() -> OperationalError:
    return OperationalError("deadlock detected", None, DeadlockDetected())


def _connection_operational_error() -> OperationalError:
    return OperationalError("connection refused", None, Exception("connection refused"))


@pytest.fixture
def otel_spans(monkeypatch):
    """Set up an in-memory exporter and patch the module-level tracer."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("app.queue.host_mq.tracer", provider.get_tracer("test"))
    yield exporter
    provider.shutdown()


@pytest.fixture
def consumer():
    """A minimal HBIMessageConsumerBase subclass for testing span behavior."""

    class _TestConsumer(HBIMessageConsumerBase):
        def __init__(self):
            self.consumer = MagicMock()
            self.flask_app = MagicMock()
            self.event_producer = MagicMock()
            self.notification_event_producer = MagicMock()
            self.processed_rows = []
            self._is_retry = False
            self._messages_pending_retry = None
            self._producer_ctx = None
            self._handler = MagicMock(return_value=OperationResult(None, None, None, None, lambda: None))

        def handle_message(self, message, headers=None):
            return self._handler(message, headers=headers)

    return _TestConsumer()


@pytest.fixture(autouse=True)
def _clean_threadctx():
    """Ensure threadctx.org_id and request_id don't leak between tests."""
    yield
    from app.logging import threadctx

    for attr in ("org_id", "request_id"):
        with contextlib.suppress(AttributeError):
            delattr(threadctx, attr)


def test_span_emitted_when_enabled(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)

    consumer._process_single_message(FakeMessage())
    consumer._end_all_deferred_spans()

    spans = otel_spans.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name.startswith("mq.process")


def test_message_span_is_child_of_current_consume_context(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)

    from app.queue import host_mq

    with host_mq.tracer.start_as_current_span("inventory process") as consume_span:
        consumer._process_single_message(FakeMessage())

    consumer._end_all_deferred_spans()

    process_spans = [span for span in otel_spans.get_finished_spans() if span.name.startswith("mq.process ")]
    assert len(process_spans) == 1
    assert process_spans[0].parent.span_id == consume_span.get_span_context().span_id


def test_no_span_when_disabled(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", False)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)

    consumer._process_single_message(FakeMessage())

    assert len(otel_spans.get_finished_spans()) == 0
    assert len(consumer.processed_rows) == 1


def test_error_emits_span_when_disabled(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", False)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)
    consumer._handler.side_effect = ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        consumer._process_single_message(FakeMessage())

    spans = otel_spans.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].status.status_code == trace.StatusCode.ERROR
    assert spans[0].attributes["hbi.error"] is True


def test_retry_emits_span_when_disabled(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", False)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)
    consumer._is_retry = True

    consumer._process_single_message(FakeMessage())
    consumer._end_all_deferred_spans()

    spans = otel_spans.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes["hbi.retry"] is True


def test_slow_message_emits_span(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", False)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 30)

    start_ns = 1_000_000_000_000
    end_ns = start_ns + 40_000_000  # 40ms > 30ms threshold
    call_count = {"n": 0}

    def fake_time_ns():
        call_count["n"] += 1
        return start_ns if call_count["n"] == 1 else end_ns

    monkeypatch.setattr("app.queue.host_mq.time.time_ns", fake_time_ns)

    consumer._process_single_message(FakeMessage())

    spans = otel_spans.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes["hbi.slow_message"] is True
    assert spans[0].attributes["hbi.duration_ms"] >= 30


def test_fast_message_no_slow_span(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", False)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 5000)

    consumer._process_single_message(FakeMessage())

    assert len(otel_spans.get_finished_spans()) == 0


def test_no_spans_when_mq_tracing_disabled(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", False)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 30)
    consumer._handler.side_effect = ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        consumer._process_single_message(FakeMessage())

    assert len(otel_spans.get_finished_spans()) == 0


def test_span_includes_org_id_and_request_id_from_threadctx(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)

    from app.logging import threadctx

    def populate_threadctx(*args, **kwargs):
        threadctx.org_id = "test_org_123"
        threadctx.request_id = "req-abc-456"
        return consumer._handler.return_value

    consumer._handler.side_effect = populate_threadctx

    consumer._process_single_message(FakeMessage())
    consumer._end_all_deferred_spans()

    spans = otel_spans.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes["rh.org_id"] == "test_org_123"
    assert spans[0].attributes["rh.request_id"] == "req-abc-456"


def test_error_span_includes_org_id_from_threadctx(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", False)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)

    from app.logging import threadctx

    def raise_with_threadctx(*args, **kwargs):
        threadctx.org_id = "error_org"
        threadctx.request_id = "error_req"
        raise ValueError("boom")

    consumer._handler.side_effect = raise_with_threadctx

    with pytest.raises(ValueError, match="boom"):
        consumer._process_single_message(FakeMessage())

    spans = otel_spans.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].status.status_code == trace.StatusCode.ERROR
    assert spans[0].attributes["rh.org_id"] == "error_org"
    assert spans[0].attributes["rh.request_id"] == "error_req"


def test_slow_span_includes_org_id_and_request_id_from_threadctx(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", False)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 30)

    start_ns = 1_000_000_000_000
    end_ns = start_ns + 40_000_000  # 40ms > 30ms threshold
    call_count = {"n": 0}

    def fake_time_ns():
        call_count["n"] += 1
        return start_ns if call_count["n"] == 1 else end_ns

    monkeypatch.setattr("app.queue.host_mq.time.time_ns", fake_time_ns)

    from app.logging import threadctx

    def populate_threadctx(*args, **kwargs):
        threadctx.org_id = "slow_org"
        threadctx.request_id = "slow_req"
        return consumer._handler.return_value

    consumer._handler.side_effect = populate_threadctx

    consumer._process_single_message(FakeMessage())

    spans = otel_spans.get_finished_spans()
    slow_spans = [s for s in spans if s.attributes.get("hbi.slow_message")]
    assert len(slow_spans) == 1
    assert slow_spans[0].attributes["rh.org_id"] == "slow_org"
    assert slow_spans[0].attributes["rh.request_id"] == "slow_req"


def test_span_without_threadctx_has_no_rh_attributes(otel_spans, consumer, monkeypatch):
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)

    from app.logging import threadctx

    for attr in ("org_id", "request_id"):
        with contextlib.suppress(AttributeError):
            delattr(threadctx, attr)

    consumer._process_single_message(FakeMessage())
    consumer._end_all_deferred_spans()

    spans = otel_spans.get_finished_spans()
    assert len(spans) == 1
    assert "rh.org_id" not in spans[0].attributes
    assert "rh.request_id" not in spans[0].attributes


def test_config_defaults(monkeypatch):
    monkeypatch.delenv("OTEL_MQ_ENABLED", raising=False)
    monkeypatch.delenv("OTEL_MQ_MESSAGE_SPANS_ENABLED", raising=False)
    monkeypatch.delenv("OTEL_MQ_SLOW_MESSAGE_MS", raising=False)

    import app.telemetry as telemetry_mod

    importlib.reload(telemetry_mod)

    assert telemetry_mod.OTEL_MQ_ENABLED is True
    assert telemetry_mod.OTEL_MQ_MESSAGE_SPANS_ENABLED is True
    assert telemetry_mod.OTEL_MQ_SLOW_MESSAGE_MS == 0

    # Clean up
    importlib.reload(telemetry_mod)


@pytest.mark.parametrize("spans_enabled", [True, False])
def test_deadlock_operational_error_is_reraised(consumer, monkeypatch, spans_enabled):
    """Deadlocks should bubble up so the event loop can retry, not kill the process."""
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", spans_enabled)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)
    consumer._handler.side_effect = _deadlock_operational_error()

    with patch("app.queue.host_mq.sys.exit") as exit_mock, pytest.raises(OperationalError):
        consumer._process_single_message(FakeMessage())

    exit_mock.assert_not_called()


@pytest.mark.parametrize("spans_enabled", [True, False])
def test_non_deadlock_operational_error_still_exits(consumer, monkeypatch, spans_enabled):
    """Non-retriable OperationalErrors should still terminate the consumer process."""
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", spans_enabled)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)
    consumer._handler.side_effect = _connection_operational_error()

    with patch("app.queue.host_mq.sys.exit") as exit_mock:
        consumer._process_single_message(FakeMessage())

    exit_mock.assert_called_once_with(3)


def test_process_message_without_span_captures_otel_context(otel_spans, consumer, monkeypatch):
    """Verify that _process_message_core stores otel_context on the result when spans are disabled."""
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", False)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)

    consumer._process_single_message(FakeMessage())

    assert len(otel_spans.get_finished_spans()) == 0
    assert len(consumer.processed_rows) == 1
    result = consumer.processed_rows[0]
    assert result.otel_context is not None


def test_end_all_deferred_spans_preserves_captured_identity(otel_spans, consumer, monkeypatch):
    """Ending a deferred span must not borrow a later message's identity."""
    from app.logging import threadctx

    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)

    def handle_message(*_args, **_kwargs):
        threadctx.org_id = "message_org"
        threadctx.request_id = "message_req"
        return OperationResult(None, None, None, None, lambda: None)

    monkeypatch.setattr(consumer, "handle_message", handle_message)
    consumer._process_single_message(FakeMessage())
    result = consumer.processed_rows[0]
    assert result.otel_span is not None

    threadctx.org_id = "enrichment_org"
    threadctx.request_id = "enrichment_req"

    consumer._end_all_deferred_spans()

    assert result.otel_span is None
    spans = otel_spans.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes["rh.org_id"] == "message_org"
    assert spans[0].attributes["rh.request_id"] == "message_req"


def test_end_all_deferred_spans_marks_error(otel_spans, consumer, monkeypatch):
    """Verify that _end_all_deferred_spans records error status on spans when an error is provided."""
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_MESSAGE_SPANS_ENABLED", True)
    monkeypatch.setattr("app.queue.host_mq.OTEL_MQ_SLOW_MESSAGE_MS", 0)

    consumer._process_single_message(FakeMessage())
    assert consumer.processed_rows[0].otel_span is not None

    error = RuntimeError("flush failed")
    consumer._end_all_deferred_spans(error=error)

    spans = otel_spans.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].status.status_code.name == "ERROR"
