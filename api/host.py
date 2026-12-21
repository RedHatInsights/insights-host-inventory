import time
from collections.abc import Callable
from enum import Enum
from functools import partial
from http import HTTPStatus

import flask
from confluent_kafka.error import KafkaError
from flask import current_app
from marshmallow import ValidationError
from sqlalchemy.exc import OperationalError

from api import api_operation
from api import build_collection_response
from api import flask_json_response
from api import metrics
from api import pagination_params
from api.cache import CACHE
from api.cache import delete_cached_system_keys
from api.cache import get_system_cache_generations
from api.cache import set_cached_system
from api.cache_key import make_system_cache_key
from api.filtering.db_filters import update_query_for_owner_id
from api.filtering.query_params import HostFilters
from api.filtering.query_params import HostListOptions
from api.host_query import build_paginated_host_list_response
from api.host_query_db import get_all_hosts
from api.host_query_db import get_host_id_by_insights_id
from api.host_query_db import get_host_ids_list
from api.host_query_db import get_host_list as get_host_list_from_db
from api.host_query_db import get_host_list_by_id_list
from api.host_query_db import get_host_tags_list_by_id_list
from api.host_query_db import get_sparse_system_profile
from api.parsing import _normalize_workspace_filters
from api.staleness_query import get_staleness_obj
from app.audit import AuditEvent
from app.audit import capture_audit_context
from app.auth import get_current_identity
from app.auth.forwarded_identity import get_satellite_forwarded_identity
from app.auth.identity import IdentityType
from app.auth.identity import to_auth_header
from app.auth.rbac import KesselResourceTypes
from app.common import inventory_config
from app.exceptions import OutboxSaveException
from app.instrumentation import get_control_rule
from app.instrumentation import log_get_host_exists_succeeded
from app.instrumentation import log_get_host_list_failed
from app.instrumentation import log_get_host_list_succeeded
from app.instrumentation import log_patch_host_failed
from app.instrumentation import log_patch_host_success
from app.logging import get_logger
from app.logging import threadctx
from app.models import Host
from app.models import HostGroupAssoc
from app.models import PatchHostSchema
from app.models import db
from app.payload_tracker import PayloadTrackerContext
from app.payload_tracker import PayloadTrackerProcessingContext
from app.payload_tracker import get_payload_tracker
from app.queue.events import EventType
from app.queue.events import build_event_and_headers
from app.security_logging import set_denied_audit_resource
from app.serialization import deserialize_canonical_facts
from app.serialization import serialize_host
from app.serialization import serialize_host_with_params
from app.serialization import serialize_uuid
from app.utils import Tag
from app.utils import check_all_ids_found
from lib.db import is_deadlock_error
from lib.feature_flags import FLAG_HBI_DEDUP_IGNORE_INSIGHTS_ID
from lib.feature_flags import get_flag_value
from lib.host_delete import delete_hosts
from lib.host_repository import find_existing_host
from lib.host_repository import find_non_culled_hosts
from lib.host_repository import get_host_list_by_id_list_from_db
from lib.host_repository import host_exists
from lib.middleware import access

FactOperations = Enum("FactOperations", ("merge", "replace"))
TAG_OPERATIONS = ("apply", "remove")

DEADLOCK_MAX_RETRIES = 3
DEADLOCK_RETRY_DELAY = 0.5

logger = get_logger(__name__)


def _apply_audited_host_update(host: Host, update: Callable[[], None], event: AuditEvent) -> bool:
    """Log the database outcome before separate post-commit publication/cache work."""
    try:
        update()
        if not db.session.is_modified(host):
            return False
        db.session.flush()  # Trigger outbox listeners before commit.
        db.session.commit()
    except Exception:
        db.session.rollback()
        # SEC-MON-REQ-1 EOI-1/11: no success record for a failed mutation/commit.
        event.emit("failure", reason="mutation_failed")
        raise
    # SEC-MON-REQ-1 EOI-1: one event for this committed host operation.
    event.emit("success")
    return True


@api_operation
@access(KesselResourceTypes.HOST.view)
@metrics.api_request_time.time()
def get_host_list(
    display_name=None,
    fqdn=None,
    hostname_or_id=None,
    insights_id=None,
    subscription_manager_id=None,
    provider_id=None,
    provider_type=None,
    updated_start=None,
    updated_end=None,
    last_check_in_start=None,
    last_check_in_end=None,
    group_name=None,
    workspace_name=None,
    group_id=None,
    workspace_id=None,
    branch_id=None,  # noqa: ARG001
    tags=None,
    page=1,
    per_page=100,
    order_by=None,
    order_how=None,
    staleness=None,
    registered_with=None,
    system_type=None,
    filter=None,
    fields=None,
    rbac_filter=None,
    get_total=True,
):
    total = 0
    host_list = ()
    owner_id = None
    current_identity = get_current_identity()

    workspace_name, workspace_id = _normalize_workspace_filters(group_name, workspace_name, group_id, workspace_id)

    has_complex_params = any(
        [
            display_name,
            fqdn,
            hostname_or_id,
            provider_id,
            provider_type,
            updated_start,
            updated_end,
            last_check_in_start,
            last_check_in_end,
            workspace_name,
            workspace_id,
            tags,
            order_by,
            order_how,
            registered_with,
            system_type,
            filter,
            fields,
        ]
    )
    is_cached_insights_client_system_query = (
        current_identity.identity_type == IdentityType.SYSTEM
        and current_identity.system
        and current_identity.system.get("cn")
        and insights_id
        and page == 1
        and not has_complex_params
    )
    system_key = None
    if is_cached_insights_client_system_query:
        owner_id = current_identity.system.get("cn")
        forwarded_identity = get_satellite_forwarded_identity(current_identity)
        generations = get_system_cache_generations(insights_id, current_identity.org_id, owner_id)
        if generations is not None:
            generation, org_generation = generations
            system_key = make_system_cache_key(
                insights_id,
                current_identity.org_id,
                owner_id,
                forwarded_identity=forwarded_identity,
                generation=generation,
                org_generation=org_generation,
            )
            stored_system = CACHE.get(system_key)
            if stored_system:
                host_list = [stored_system]
                total = 1 if get_total else None
                json_data = build_paginated_host_list_response(total, page, per_page, host_list, serialize_hosts=False)
                metrics.api_cached_systems_hit.inc()
                return flask_json_response(json_data)

    try:
        host_list, total, additional_fields, system_profile_fields = get_host_list_from_db(
            HostFilters(
                display_name=display_name,
                fqdn=fqdn,
                hostname_or_id=hostname_or_id,
                insights_id=insights_id,
                subscription_manager_id=subscription_manager_id,
                provider_id=provider_id,
                provider_type=provider_type,
                updated_start=updated_start,
                updated_end=updated_end,
                last_check_in_start=last_check_in_start,
                last_check_in_end=last_check_in_end,
                group_name=workspace_name,
                group_ids=workspace_id,
                tags=tags,
                staleness=staleness,
                registered_with=registered_with,
                system_type=system_type,
                query_filter=filter,
                rbac_filter=rbac_filter,
            ),
            HostListOptions(
                page=page,
                per_page=per_page,
                order_by=order_by,
                order_how=order_how,
                fields=fields,
                get_total=get_total,
            ),
        )
    except ValueError as e:
        log_get_host_list_failed(logger)
        flask.abort(400, str(e))

    json_data = build_paginated_host_list_response(
        total, page, per_page, host_list, additional_fields, system_profile_fields
    )
    if is_cached_insights_client_system_query and len(host_list) == 1 and system_key is not None:
        output_host = serialize_host_with_params(host_list[0])
        set_cached_system(system_key, output_host)

    return flask_json_response(json_data)


@api_operation
@access(KesselResourceTypes.HOST.delete)
@metrics.api_request_time.time()
def delete_hosts_by_filter(
    display_name=None,
    fqdn=None,
    hostname_or_id=None,
    insights_id=None,
    subscription_manager_id=None,
    provider_id=None,
    provider_type=None,
    updated_start=None,
    updated_end=None,
    last_check_in_start=None,
    last_check_in_end=None,
    group_name=None,
    workspace_name=None,
    group_id=None,
    workspace_id=None,
    registered_with=None,
    system_type=None,
    staleness=None,
    tags=None,
    filter=None,
    rbac_filter=None,
):
    workspace_name, workspace_id = _normalize_workspace_filters(group_name, workspace_name, group_id, workspace_id)

    if not any(
        [
            display_name,
            fqdn,
            hostname_or_id,
            insights_id,
            subscription_manager_id,
            provider_id,
            provider_type,
            updated_start,
            updated_end,
            last_check_in_start,
            last_check_in_end,
            workspace_name,
            workspace_id,
            registered_with,
            system_type,
            staleness,
            tags,
            filter,
        ]
    ):
        logger.error("bulk-delete operation needs at least one input property to filter on.")
        flask.abort(400, "bulk-delete operation needs at least one input property to filter on.")

    try:
        ids_list = get_host_ids_list(
            HostFilters(
                display_name=display_name,
                fqdn=fqdn,
                hostname_or_id=hostname_or_id,
                insights_id=insights_id,
                subscription_manager_id=subscription_manager_id,
                provider_id=provider_id,
                provider_type=provider_type,
                updated_start=updated_start,
                updated_end=updated_end,
                last_check_in_start=last_check_in_start,
                last_check_in_end=last_check_in_end,
                group_name=workspace_name,
                group_ids=workspace_id,
                registered_with=registered_with,
                system_type=system_type,
                staleness=staleness,
                tags=tags,
                query_filter=filter,
                rbac_filter=rbac_filter,
            ),
            identity=get_current_identity(),
        )
    except ValueError as err:
        log_get_host_list_failed(logger)
        flask.abort(400, str(err))

    try:
        delete_count = _delete_host_list(ids_list, rbac_filter) if ids_list else 0
    except KafkaError:
        logger.error("Kafka server not available")
        flask.abort(503)

    json_data = {"hosts_found": len(ids_list), "hosts_deleted": delete_count}

    return flask_json_response(json_data, HTTPStatus.ACCEPTED)


def _delete_host_list(host_id_list, rbac_filter):
    frontend_origin = flask.request.headers.get("x-rh-frontend-origin", "")
    initiated_by_frontend = frontend_origin == "hcc"

    current_identity = get_current_identity()
    payload_tracker = get_payload_tracker(
        account=current_identity.account_number, org_id=current_identity.org_id, request_id=threadctx.request_id
    )

    with PayloadTrackerContext(
        payload_tracker, received_status_message="delete operation", current_operation="delete"
    ):
        query = get_host_list_by_id_list_from_db(host_id_list, current_identity, rbac_filter)

        deleted_id_set = set()
        deadlock_exhausted = False

        for attempt in range(1, DEADLOCK_MAX_RETRIES + 1):
            try:
                result_list = delete_hosts(
                    query,
                    current_app.event_producer,
                    current_app.notification_event_producer,
                    inventory_config().host_delete_chunk_size,
                    identity=current_identity,
                    control_rule=get_control_rule(),
                    initiated_by_frontend=initiated_by_frontend,
                )

                for r in result_list:
                    deleted_id_set.add(str(r.row.id))

                break
            except (OperationalError, OutboxSaveException) as e:
                is_deadlock = (
                    is_deadlock_error(e) if isinstance(e, OperationalError) else is_deadlock_error(e.__cause__)
                )
                if not is_deadlock:
                    raise

                logger.warning(
                    "Deadlock detected during host deletion (attempt %d/%d)",
                    attempt,
                    DEADLOCK_MAX_RETRIES,
                )
                db.session.rollback()

                if attempt == DEADLOCK_MAX_RETRIES:
                    deadlock_exhausted = True
                    break

                time.sleep(DEADLOCK_RETRY_DELAY)

        deleted_id_list = sorted(deleted_id_set)

        for host_id in host_id_list:
            tracker_message = "deleted host" if host_id in deleted_id_list else "not deleted host"

            with PayloadTrackerProcessingContext(
                payload_tracker, processing_status_message=tracker_message
            ) as payload_tracker_processing_ctx:
                payload_tracker_processing_ctx.inventory_id = host_id

        if deadlock_exhausted:
            logger.warning("Exhausted all deadlock retry attempts during host deletion")
            flask.abort(409, "Concurrent operation conflict. Please retry later.")

    return len(deleted_id_list)


@api_operation
@access(KesselResourceTypes.HOST.delete)
@metrics.api_request_time.time()
def delete_all_hosts(confirm_delete_all=None, rbac_filter=None):
    if not confirm_delete_all:
        logger.error("To delete all hosts, provide confirm_delete_all=true in the request.")
        flask.abort(400, "To delete all hosts, provide confirm_delete_all=true in the request.")

    try:
        ids_list = get_all_hosts()
    except ValueError as err:
        log_get_host_list_failed(logger)
        flask.abort(400, str(err))

    try:
        delete_count = _delete_host_list(ids_list, rbac_filter)
    except KafkaError:
        logger.error("Kafka server not available")
        flask.abort(503)

    json_data = {"hosts_found": len(ids_list), "hosts_deleted": delete_count}

    return flask_json_response(json_data, HTTPStatus.ACCEPTED)


@api_operation
@access(KesselResourceTypes.HOST.delete, id_param="host_id_list")
@metrics.api_request_time.time()
def delete_host_by_id(host_id_list, rbac_filter=None):
    found_hosts = get_host_list_by_id_list_from_db(host_id_list, get_current_identity(), rbac_filter).all()
    check_all_ids_found(host_id_list, found_hosts, "host")

    delete_count = _delete_host_list(host_id_list, rbac_filter)

    if not delete_count:
        flask.abort(HTTPStatus.NOT_FOUND, "No hosts found for deletion.")

    return flask_json_response({}, HTTPStatus.OK)


@api_operation
@access(KesselResourceTypes.HOST.view, id_param="host_id_list")
@metrics.api_request_time.time()
def get_host_by_id(host_id_list, page=1, per_page=100, order_by=None, order_how=None, fields=None, rbac_filter=None):
    try:
        host_list, total, additional_fields, system_profile_fields = get_host_list_by_id_list(
            host_id_list, page, per_page, order_by, order_how, fields, rbac_filter
        )
        check_all_ids_found(host_id_list, host_list, "host", total=total)
    except ValueError as e:
        log_get_host_list_failed(logger)
        flask.abort(400, str(e))

    log_get_host_list_succeeded(logger, host_list)

    json_data = build_paginated_host_list_response(
        total, page, per_page, host_list, additional_fields, system_profile_fields
    )
    return flask_json_response(json_data)


@api_operation
@access(KesselResourceTypes.HOST.view, id_param="host_id_list")
@metrics.api_request_time.time()
def get_host_system_profile_by_id(
    host_id_list, page=1, per_page=100, order_by=None, order_how=None, fields=None, rbac_filter=None
):
    try:
        total, host_list = get_sparse_system_profile(
            host_id_list, page, per_page, order_by, order_how, fields, rbac_filter
        )
        check_all_ids_found(host_id_list, host_list, "host", total=total)
    except ValueError as e:
        log_get_host_list_failed(logger)
        flask.abort(400, str(e))

    json_output = build_collection_response(host_list, page, per_page, total)
    return flask_json_response(json_output)


def _emit_patch_event(serialized_host, host):
    metadata = {"b64_identity": to_auth_header(get_current_identity())}
    event, headers = build_event_and_headers(
        EventType.updated,
        host,
        serialized_host=serialized_host,
        platform_metadata=metadata,
    )
    if not host_exists(host.id, org_id=host.org_id, session=db.session):
        logger.warning(f"Skipping update event for host {host.id}: host no longer exists")
        return
    current_app.event_producer.write_event(event, str(host.id), headers, wait=True)


@api_operation
@access(KesselResourceTypes.HOST.update, id_param="host_id_list")
@metrics.api_request_time.time()
def patch_host_by_id(host_id_list, body, rbac_filter=None):
    try:
        validated_patch_host_data = PatchHostSchema().load(body)
    except ValidationError as e:
        logger.exception(f"Input validation error while patching host: {host_id_list} - {body}")
        return ({"status": 400, "title": "Bad Request", "detail": str(e.messages), "type": "unknown"}, 400)

    current_identity = get_current_identity()
    audit_context = capture_audit_context(current_identity)
    query = get_host_list_by_id_list_from_db(host_id_list, current_identity, rbac_filter)
    hosts_to_update = query.all()

    if len(hosts_to_update) != len(set(host_id_list)):
        log_patch_host_failed(logger, host_id_list)
        check_all_ids_found(host_id_list, hosts_to_update, "host")

    staleness = get_staleness_obj(current_identity.org_id)

    for host in hosts_to_update:
        event = AuditEvent("UPDATE", "host", str(host.id), audit_context)
        if _apply_audited_host_update(host, partial(host.patch, validated_patch_host_data), event):
            serialized_host = serialize_host(host, staleness=staleness)
            _emit_patch_event(serialized_host, host)
            insights_id = serialize_uuid(host.insights_id)
            owner_id = serialize_uuid(host.static_system_profile.owner_id) if host.static_system_profile else None
            if insights_id and owner_id:
                delete_cached_system_keys(insights_id=insights_id, org_id=current_identity.org_id, owner_id=owner_id)

    log_patch_host_success(logger, host_id_list)
    return flask_json_response({}, HTTPStatus.OK)


@api_operation
@access(KesselResourceTypes.HOST.update, id_param="host_id_list")
@metrics.api_request_time.time()
def replace_facts(host_id_list, namespace, body, rbac_filter=None):
    return update_facts_by_namespace(FactOperations.replace, host_id_list, namespace, body, rbac_filter)


@api_operation
@access(KesselResourceTypes.HOST.update, id_param="host_id_list")
@metrics.api_request_time.time()
def merge_facts(host_id_list, namespace, body, rbac_filter=None):
    if not body:
        error_msg = "ERROR: Invalid request.  Merging empty facts into existing facts is a no-op."
        logger.debug(error_msg)
        return error_msg, 400

    return update_facts_by_namespace(FactOperations.merge, host_id_list, namespace, body, rbac_filter)


def update_facts_by_namespace(operation, host_id_list, namespace, fact_dict, rbac_filter):
    current_identity = get_current_identity()
    audit_context = capture_audit_context(current_identity)
    filters = (
        Host.org_id == current_identity.org_id,
        Host.id.in_(host_id_list),
        Host.facts.has_key(namespace),
    )

    query = Host.query.outerjoin(HostGroupAssoc).filter(*filters).group_by(Host.org_id, Host.id)

    if rbac_filter and "groups" in rbac_filter:
        count_before_rbac_filter = find_non_culled_hosts(
            update_query_for_owner_id(current_identity, query), current_identity.org_id
        ).count()
        filters += (HostGroupAssoc.group_id.in_(rbac_filter["groups"]),)

        query = Host.query.outerjoin(HostGroupAssoc).filter(*filters).group_by(Host.org_id, Host.id)

        if (
            count_before_rbac_filter
            != find_non_culled_hosts(
                update_query_for_owner_id(current_identity, query), current_identity.org_id
            ).count()
        ):
            set_denied_audit_resource(KesselResourceTypes.HOST.name, host_id_list)
            flask.abort(HTTPStatus.FORBIDDEN, "You do not have access to all of the requested hosts.")

    hosts_to_update = find_non_culled_hosts(
        update_query_for_owner_id(current_identity, query), current_identity.org_id
    ).all()

    logger.debug("hosts_to_update:%s", hosts_to_update)

    if len(hosts_to_update) != len(set(host_id_list)):
        error_msg = (
            "ERROR: The number of hosts requested does not match the number of hosts found in the host database.  "
            "This could happen if the namespace does not exist or the org_id associated with the call does "
            "not match the org_id associated with one or more the hosts.  Rejecting the fact change request."
        )
        logger.debug(error_msg)
        return error_msg, 404

    staleness = get_staleness_obj(current_identity.org_id)

    for host in hosts_to_update:
        if operation is FactOperations.replace:
            update = partial(host.replace_facts_in_namespace, namespace, fact_dict)
        else:
            update = partial(host.merge_facts_in_namespace, namespace, fact_dict)

        event = AuditEvent("UPDATE", "host_facts", f"{host.id}:{namespace}", audit_context)
        if _apply_audited_host_update(host, update, event):
            serialized_host = serialize_host(host, staleness=staleness)
            _emit_patch_event(serialized_host, host)
            insights_id = serialize_uuid(host.insights_id)
            owner_id = serialize_uuid(host.static_system_profile.owner_id) if host.static_system_profile else None
            if insights_id and owner_id:
                delete_cached_system_keys(insights_id=insights_id, org_id=current_identity.org_id, owner_id=owner_id)

    logger.debug("hosts_to_update:%s", hosts_to_update)

    return 200


@api_operation
@access(KesselResourceTypes.HOST.view, id_param="host_id_list")
@metrics.api_request_time.time()
def get_host_tag_count(host_id_list, page=1, per_page=100, order_by=None, order_how=None, rbac_filter=None):
    limit, offset = pagination_params(page, per_page)
    found_hosts = get_host_list_by_id_list_from_db(host_id_list, get_current_identity(), rbac_filter).all()
    check_all_ids_found(host_id_list, found_hosts, "host")

    host_list, total = get_host_tags_list_by_id_list(host_id_list, limit, offset, order_by, order_how, rbac_filter)

    counts = {host_id: len(host_tags) for host_id, host_tags in host_list.items()}
    return _build_paginated_host_tags_response(total, page, per_page, counts)


@api_operation
@access(KesselResourceTypes.HOST.view, id_param="host_id_list")
@metrics.api_request_time.time()
def get_host_tags(host_id_list, page=1, per_page=100, order_by=None, order_how=None, search=None, rbac_filter=None):
    limit, offset = pagination_params(page, per_page)
    found_hosts = get_host_list_by_id_list_from_db(host_id_list, get_current_identity(), rbac_filter).all()
    check_all_ids_found(host_id_list, found_hosts, "host")

    host_list, total = get_host_tags_list_by_id_list(host_id_list, limit, offset, order_by, order_how, rbac_filter)

    filtered_list = {host_id: Tag.filter_tags(host_tags, search) for host_id, host_tags in host_list.items()}

    return _build_paginated_host_tags_response(total, page, per_page, filtered_list)


def _build_paginated_host_tags_response(total, page, per_page, tags_list):
    json_output = build_collection_response(tags_list, page, per_page, total)
    return flask_json_response(json_output)


@api_operation
@access(KesselResourceTypes.HOST.update)
@metrics.api_request_time.time()
def host_checkin(
    body,
    branch_id=None,  # noqa: ARG001
    rbac_filter=None,  # noqa: ARG001, required for all API endpoints, not needed for host checkins
):
    current_identity = get_current_identity()
    canonical_facts = deserialize_canonical_facts(body)
    existing_host = find_existing_host(
        current_identity,
        canonical_facts,
        nomatch_insights_id=get_flag_value(FLAG_HBI_DEDUP_IGNORE_INSIGHTS_ID, current_identity.org_id),
    )
    staleness = get_staleness_obj(current_identity.org_id)
    if existing_host:
        event = AuditEvent("CHECK_IN", "host", str(existing_host.id), capture_audit_context(current_identity))
        _apply_audited_host_update(existing_host, existing_host._update_last_check_in_date, event)
        serialized_host = serialize_host(existing_host, staleness=staleness)
        _emit_patch_event(serialized_host, existing_host)
        insights_id = serialize_uuid(existing_host.insights_id)
        static_sp = existing_host.static_system_profile
        owner_id = serialize_uuid(static_sp.owner_id) if static_sp else None
        if insights_id and owner_id:
            delete_cached_system_keys(insights_id=insights_id, org_id=current_identity.org_id, owner_id=owner_id)
        return flask_json_response(serialized_host, 201)
    else:
        flask.abort(404, "No hosts match the provided canonical facts.")


@api_operation
@access(KesselResourceTypes.HOST.view)
@metrics.api_request_time.time()
def get_host_exists(
    insights_id,
    branch_id=None,  # noqa: ARG001
    rbac_filter=None,
):
    host_id = get_host_id_by_insights_id(insights_id, rbac_filter)

    if not host_id:
        flask.abort(404, f"No host found for Insights ID '{insights_id}'.")

    log_get_host_exists_succeeded(logger, host_id)
    return flask_json_response({"id": host_id})
