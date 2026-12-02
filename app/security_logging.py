"""Audit HTTP security rejections, including failures before Flask dispatch."""

from dataclasses import replace

from connexion.context import context as connexion_context
from connexion.lifecycle import ConnexionRequest
from opentelemetry import trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from starlette.types import ASGIApp
from starlette.types import Message
from starlette.types import Receive
from starlette.types import Scope
from starlette.types import Send

from app.audit import AuditContext
from app.audit import capture_audit_context
from app.audit import guard_audit_logging
from app.audit import log_audit_event
from app.auth.identity import Identity

_AUDIT_TRACE_KEY = "hbi_security_audit_trace"
_DENIED_RESOURCE_KEY = "hbi_security_audit_denied_resource"


def set_denied_audit_resource(resource_type: str, resource_ids: list[str]) -> None:
    """Share the target of a confirmed authorization denial with the audit middleware."""
    with guard_audit_logging():
        connexion_context[_DENIED_RESOURCE_KEY] = (resource_type, ", ".join(map(str, resource_ids)))


def _capture_context(request: ConnexionRequest, status: int) -> AuditContext:
    identity = request.context.get("user")
    if status == 401 or not isinstance(identity, Identity):
        identity = None
    return capture_audit_context(identity, request_id=request.headers.get("x-rh-insights-request-id"))


def snapshot_security_audit_trace(span: trace.Span | None, environ: dict) -> None:
    """Retain the server span at creation, even if dispatch later raises a denial.

    Called by the existing Flask OTel request hook, including for unsampled spans.
    No new span is created and no request payload or identity is decoded here.
    """
    scope = environ.get("asgi.scope")
    if scope is not None and span is not None:
        with guard_audit_logging():
            span_context = span.get_span_context()
            if span_context.is_valid:
                ConnexionRequest(scope).context[_AUDIT_TRACE_KEY] = span_context


def _audit_http_rejection(request: ConnexionRequest, status: int) -> None:
    unauthenticated = status == 401
    context = request.context
    denied_resource = None if unauthenticated else context.get(_DENIED_RESOURCE_KEY)
    if status == 404 and denied_resource is None:
        return

    audit_context = _capture_context(request, status)
    if audit_context.trace_id is None:
        server_span = context.get(_AUDIT_TRACE_KEY)
        if isinstance(server_span, trace.SpanContext) and server_span.is_valid:
            audit_context = replace(
                audit_context,
                trace_id=f"{server_span.trace_id:032x}",
                span_id=f"{server_span.span_id:016x}",
            )
    if audit_context.trace_id is None:
        # Pre-Flask rejections can carry an incoming trace ID without a local span.
        remote = trace.get_current_span(TraceContextTextMapPropagator().extract(request.headers)).get_span_context()
        if remote.is_valid:
            audit_context = replace(audit_context, trace_id=f"{remote.trace_id:032x}")

    reason = "permission_denied"
    if unauthenticated:
        has_credentials = request.headers.get("x-rh-identity") or request.headers.get("authorization")
        reason = "invalid_credentials" if has_credentials else "missing_credentials"
    resource_type, resource_id = denied_resource or ("http_request", request.scope["path"])
    # SEC-MON-REQ-1 EOI-7/8: only verified identity and static reasons.
    log_audit_event(
        action="AUTHENTICATE" if unauthenticated else request.method,
        resource_type=resource_type,
        resource_id=resource_id,
        outcome="failure",
        context=audit_context,
        reason=reason,
    )


class SecurityAuditMiddleware:
    """Observe final authentication and authorization rejections.

    Install before Connexion's exception middleware so framework rejections (including
    missing credentials) and endpoint responses share the same single audit boundary.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = None
        with guard_audit_logging():
            audit_request = ConnexionRequest(scope)
            # Establish the shared context before routers copy the ASGI scope.
            _ = audit_request.context
            request = audit_request
        audited = False

        async def audit_send(message: Message) -> None:
            nonlocal audited
            if (
                request is not None
                and message["type"] == "http.response.start"
                and message["status"] in (401, 403, 404)
                and not audited
            ):
                audited = True
                with guard_audit_logging():
                    _audit_http_rejection(request, message["status"])
            await send(message)

        await self.app(scope, receive, audit_send)
