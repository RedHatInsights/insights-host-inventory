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

## Host operations and transaction boundaries

Emit one success record per completed host operation that commits. Collectors
can buffer and forward those records in batches while preserving each record.

Measure records/second and average serialized bytes per resource type with a
representative workload, including reaper. Daily uncompressed
GB is `records_per_second * average_record_bytes * 86400 / 1e9`; message counts alone
underestimate messages with multiple host operations. Use these measurements to
size forwarding and retention in [Phase 3 (RHINENG-33800)](https://issues.redhat.com/browse/RHINENG-33800).

| Operation | Action / resource type / identifier |
|---|---|
| Host patch | `UPDATE` / `host` / host UUID |
| Explicit host check-in | `CHECK_IN` / `host` / host UUID |
| Replace/merge a facts namespace | `UPDATE` / `host_facts` / `host_UUID:namespace` |
| Bulk tags | `UPDATE` / `host_tags` / each changed host UUID |
| Delete by ID/filter/all, including callers of the shared deletion helper | `DELETE` / `host` / each deleted host UUID |

The feature-gated non-production `/_admin/hosts` endpoint uses a separate write path
outside this audit scope.

`AuditEvent` carries only scalar identifiers and an immutable context snapshot.
Capture it while the original request/message context is active, then emit success
after the applicable transaction commits. Patch/facts commit per changed host;
tags and deletes commit per chunk. Earlier chunks remain successful if a later
chunk rolls back. A no-op patch or tag update produces no mutation success
event. The tag API's processed count includes unchanged hosts and excludes
rolled-back batches. Bodies, facts values, tag values and display names are excluded.

Patch/facts publish business events after DB commit. A later Kafka
publication failure does not turn the committed mutation into a database failure.
The deletion helper retains its existing pre-commit publication sequence; a failed
publication rolls back that chunk. Its results and success callbacks are released
after commit. This does not make DB/Kafka effects atomic or delivery exactly once.

Write and commit failures use static reasons such as `mutation_failed`,
`tag_update_failed`, `delete_failed` and `publication_unavailable`.
For tags, a failed host's unflushed state is expired so it cannot leak into the
successful remainder of the chunk.

## Reaper

Reaper's existing `delete_hosts(..., control_rule="REAPER")` call emits one
`DELETE / host` record per committed host, with `principal=host-delete:REAPER`,
`principal_type=SystemActor`, the host UUID and its organization. These records
cover the customer mutation and privileged automated operation together. An empty
run produces no mutation record; no duplicate job-run audit record is added.
Interruption or a write/publication/commit failure rolls back the current chunk
and emits failures for its attempted hosts. Earlier committed chunks stay successful.
Graceful interruption uses reason `interrupted`; write failures use `delete_failed`.

The initial job scope covers reaper and existing callers of the shared deletion
helper. Direct writes in `create_ungrouped_host_groups.py` and
`assign_ungrouped_hosts_to_groups.py` are not instrumented by the API transaction
helpers. Their applicability and remaining mutation coverage are tracked in
[Phase 1 (RHINENG-33798)](https://issues.redhat.com/browse/RHINENG-33798);
this scope boundary is not a compliance exemption for those repair jobs.

The deletion helper locks the selected host rows through commit. Caller filters,
joins, grouping and chunk limits stay in a candidate subquery; the outer query
locks only the matching host rows by both host ID and organization. This supports
the grouped RBAC queries and retains ORM deletion/outbox hooks. It prevents another
transaction's removal from being reported as this process's successful deletion.
Competing writers wait for the chunk transaction; this adds no per-host SELECT.
It does not introduce DB/Kafka atomicity or redefine mutable eligibility predicates.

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

Emit one record per committed host operation. No-ops and rolled-back work do not
produce mutation-success records. Log failures with `outcome="failure"` and a
safe static `reason`.

For jobs, use `capture_audit_context(system_actor="host-reaper", org_id=host_org_id)`.
For messages, pass the validated identity and explicit `request_id`. Omit the
identity for unauthenticated failures. Synthetic identities and shared secrets
do not establish an individual caller. Never include credentials or payloads.
