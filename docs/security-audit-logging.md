# HBI audit logging

Use `app.audit` for SEC-MON-REQ-1 operation results. The default configuration
emits one JSON record per line to stdout through `inventory.audit` at `INFO`
for success and `WARNING` for failure.
Custom `INVENTORY_LOGGING_CONFIG_FILE` configurations must retain the audit logger,
handler and formatter.

## Authentication and authorization

The HTTP boundary emits one record with `outcome="failure"` for each 401, 403
or permission denial concealed as a 404. When the target is known, denials use
its domain `resource_type` and the denied IDs as `resource_id` when available.
A host facts denial rejects the whole batch and records the requested host IDs.
Multiple IDs are separated by commas. Other 401 and 403 events use
`resource_type="http_request"` and the request path as `resource_id`.
Query strings, raw headers, and request bodies are excluded.

| Response | Action | Reason |
|---|---|---|
| 401 | `AUTHENTICATE` | `missing_credentials` or `invalid_credentials` |
| 403 or concealed 404 | Attempted HTTP method | `permission_denied` |

401 records leave actor and tenant unknown; 403 records use an already validated
identity when available. Accepted alternative authentication schemes produce no
failure event. HTTP request/trace context is retained through final response handling.

The authorization check marks concealed 404s for auditing. Audit errors produce
a static diagnostic when logging is available. HTTP responses and Kafka
rejections retain their original outcomes.

Bulk-tag credential parsing, ingress identity/owner checks and export security
checks emit explicit events where they bypass the HTTP boundary. Export schema
credential failures are logged only for a validated HBI target, using a validated
export UUID for correlation when available.
Export permission denials emit an `EXPORT` failure with the validated identity
and export UUID.
Export diagnostics use static messages with the export ID or status when available.
Export consumer error spans record the error status without exception details.
Owner-mismatch records use the `ingress-consumer` system actor for identity-free
RHSM messages. The host identifier is null when the host is unresolved.

## Host operations

Emit one success record per committed host change. Patch and facts updates
commit per host. Bulk tags and deletes commit in batches. An attempted change
that rolls back emits a failure record with a static reason. Skip success
records for no-op patches and tag updates.

| Operation | Action | Resource type | Resource ID |
|---|---|---|---|
| Patch host | `UPDATE` | `host` | Host UUID |
| Check in | `CHECK_IN` | `host` | Host UUID |
| Replace or merge facts | `UPDATE` | `host_facts` | `host_UUID:namespace` |
| Bulk tag update | `UPDATE` | `host_tags` | Host UUID |
| Delete host | `DELETE` | `host` | Host UUID |

## Reaper

Reaper records the host's organization, `principal=host-delete:REAPER`, and
`principal_type=SystemActor` for each deletion. An interrupted batch rolls
back and logs `reason=interrupted` for each attempted deletion.

## Event fields

| Field | Meaning |
|---|---|
| `timestamp` | UTC emission time in ISO 8601 format. |
| `logger`, `level`, `message` | `inventory.audit`, `INFO` or `WARNING`, and `Security audit event`. |
| `action`, `resource_type`, `resource_id` | Static operation name, resource kind and affected identifier; unknown identifiers are null. |
| `outcome` | `success` or `failure` for the recorded operation or attempt. |
| `principal`, `principal_type`, `org_id` | Validated actor and tenant, or an explicitly supplied system actor and tenant scope. Unknown values remain null. |
| `request_id` | HTTP `x-rh-insights-request-id` or explicit message correlation; no thread-local fallback. |
| `trace_id`, `span_id` | Active OTel context, independent of sampling; null when unavailable. |
| `user_ip` | Original-user IP when supplied explicitly. The current HBI emitters leave this field null. |
| `reason` | Optional allowlisted result code, such as `permission_denied`; unknown codes become `unspecified_reason`. |

## Usage

Capture the immutable context while the validated identity and original request
are available. Carry it with deferred work and emit success after commit.

```python
from app.audit import capture_audit_context
from app.audit import log_audit_event

context = capture_audit_context(current_identity)

# SEC-MON-REQ-1 EOI-1: emit after the host change commits.
log_audit_event(
    action="UPDATE",
    resource_type="host",
    resource_id=host_id,
    outcome="success",
    context=context,
)
```

Log failures with `outcome="failure"` and an allowlisted `reason`.

For jobs, use `capture_audit_context(system_actor="host-reaper", org_id=host_org_id)`.
For messages, pass the validated identity and explicit `request_id`. Omit the
identity for unauthenticated failures. Synthetic identities and shared secrets
do not establish an individual caller. Never include credentials or payloads.
