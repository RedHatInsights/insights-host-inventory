"""Async audit records follow actual database and receiver outcomes."""

import pytest
from opentelemetry import propagate
from opentelemetry.propagators.composite import CompositePropagator

from app import audit

pytestmark = pytest.mark.usefixtures("restore_thread_context")


@pytest.mark.parametrize("headers", [{}, {"traceparent": "private-invalid-trace"}])
def test_missing_producer_trace_does_not_inherit_batch_trace(headers, otel_provider):
    provider, _ = otel_provider()
    with provider.get_tracer(__name__).start_as_current_span("unrelated batch"):
        context = audit.with_message_audit_trace(audit.capture_audit_context(), headers, local_span=False)
    assert context.trace_id is None and context.span_id is None


def test_message_audit_trace_honors_configured_propagator():
    previous = propagate.get_global_textmap()
    try:
        propagate.set_global_textmap(CompositePropagator([]))
        context = audit.with_message_audit_trace(
            audit.capture_audit_context(),
            {"traceparent": "00-1234567890abcdef1234567890abcdef-1234567890abcdef-01"},
            local_span=False,
        )
    finally:
        propagate.set_global_textmap(previous)
    assert context.trace_id is None and context.span_id is None
