"""
Inventory Views API - Host Views Endpoint

This module provides the /beta/hosts-view endpoint that returns host data
combined with application-specific metrics (Advisor, Vulnerability, etc.)
"""

from http import HTTPStatus

import flask

from api import api_operation
from api import flask_json_response
from api import metrics
from api.filtering.app_data_sorting import get_app_name_from_sort
from api.filtering.query_params import HostFilters
from api.filtering.query_params import HostListOptions
from api.host_query_db import get_host_list_for_views
from api.staleness_query import get_staleness_obj
from app.auth import get_current_identity
from app.auth.rbac import KesselResourceTypes
from app.instrumentation import log_get_host_list_failed
from app.logging import get_logger
from app.models.database import db
from app.models.host_app_data import get_app_data_models
from app.serialization import serialize_host
from lib.middleware import access
from lib.middleware import get_allowed_app_services

logger = get_logger(__name__)


def _validate_sort_authorization(order_by, allowed_apps):
    """Reject sorting by an unauthorized service's field."""
    if allowed_apps is None or not order_by:
        return

    sort_app = get_app_name_from_sort(order_by)
    if sort_app and sort_app not in allowed_apps:
        flask.abort(HTTPStatus.FORBIDDEN, f"Insufficient permissions to sort by '{order_by}'")


def _validate_filter_authorization(filter_, allowed_apps, known_apps):
    """Reject filtering by an unauthorized service's field."""
    if allowed_apps is None or not filter_:
        return

    denied_filters = [k for k in filter_ if k in known_apps and k not in allowed_apps]
    if denied_filters:
        flask.abort(HTTPStatus.FORBIDDEN, f"Insufficient permissions to filter by {denied_filters}")


def _validate_advisor_filter_authorization(recommendation_severity, incident_status, allowed_apps):
    """Reject advisor host filters when the user lacks advisor read permission."""
    if allowed_apps is None:
        return
    if (recommendation_severity or incident_status) and "advisor" not in allowed_apps:
        flask.abort(HTTPStatus.FORBIDDEN, "Insufficient permissions to filter by advisor")


def _validate_vulnerability_filter_authorization(cve_severity, known_exploit, security_rule, allowed_apps):
    """Reject vulnerability host filters when the user lacks vulnerability read permission."""
    if allowed_apps is None:
        return
    if (cve_severity or known_exploit or security_rule) and "vulnerability" not in allowed_apps:
        flask.abort(HTTPStatus.FORBIDDEN, "Insufficient permissions to filter by vulnerability")


def _validate_patch_filter_authorization(installable_advisory_type, template, allowed_apps):
    """Reject Content host filters when the user lacks patch read permission."""
    if allowed_apps is None:
        return
    if (installable_advisory_type or template) and "patch" not in allowed_apps:
        flask.abort(HTTPStatus.FORBIDDEN, "Insufficient permissions to filter by patch")


def _validate_malware_filter_authorization(last_scan_result, last_scan_start, last_scan_end, allowed_apps):
    """Reject Malware host filters when the user lacks malware read permission."""
    if allowed_apps is None:
        return
    if (last_scan_result or last_scan_start or last_scan_end) and "malware" not in allowed_apps:
        flask.abort(HTTPStatus.FORBIDDEN, "Insufficient permissions to filter by malware")


def _validate_compliance_filter_authorization(
    policy_assignment, compliance_last_scan_start, compliance_last_scan_end, allowed_apps
):
    """Reject Compliance host filters when the user lacks compliance read permission."""
    if allowed_apps is None:
        return
    if (
        policy_assignment or compliance_last_scan_start or compliance_last_scan_end
    ) and "compliance" not in allowed_apps:
        flask.abort(HTTPStatus.FORBIDDEN, "Insufficient permissions to filter by compliance")


def _parse_sparse_fields(fields: dict | None) -> dict[str, list[str] | None]:
    """
    Parse sparse fields parameter into {app_name: [fields] or None for all}.
    Returns all apps if fields is omitted or contains only invalid apps.

    Per JSON:API spec (https://jsonapi.org/format/#fetching-sparse-fieldsets):
    - fields[app]=field1,field2 → return only those fields
    - fields[app]=true → return all fields for that app
    - fields[app]= (empty) → return no fields (empty object)

    Meta-key:
    - fields[app_data]=true → return all apps with all fields (explicit shorthand)
    """
    available_apps = get_app_data_models()

    if not fields:
        return {app_name: None for app_name in available_apps.keys()}

    # Handle meta-key: fields[app_data]=true means "return all apps with all fields"
    # This is handled explicitly to avoid accidental behavior if an "app_data" model is ever added
    if "app_data" in fields:
        return {app_name: None for app_name in available_apps.keys()}

    result: dict[str, list[str] | None] = {}

    for app_name, value in fields.items():
        if app_name not in available_apps:
            continue
        # value is a dict like {"field1": True, "field2": True} from custom_fields_parser
        if isinstance(value, dict):
            field_names = [k for k in value.keys() if k]
            # fields[app]=true means all fields
            if field_names == ["true"]:
                result[app_name] = None
            else:
                # Empty list means no fields (per JSON:API spec)
                result[app_name] = field_names

    return result if result else {app_name: None for app_name in available_apps.keys()}


def _filter_app_data_fields(app_data: dict, requested_fields: list[str] | None) -> dict:
    """Filter app data to only include requested fields (None means all, empty list means none)."""
    if requested_fields is None:
        return app_data
    if not requested_fields:
        return {}
    return {k: v for k, v in app_data.items() if k in requested_fields}


def _fetch_app_data_for_hosts(
    host_ids: list, org_id: str, fields: dict | None = None, allowed_apps: set[str] | None = None
) -> dict:
    """Fetch app data for hosts, filtered by requested fields and allowed services."""
    if not host_ids:
        return {}

    result: dict[str, dict] = {str(host_id): {} for host_id in host_ids}
    parsed_fields = _parse_sparse_fields(fields)

    if allowed_apps is not None:
        parsed_fields = {k: v for k, v in parsed_fields.items() if k in allowed_apps}

    all_models = get_app_data_models()

    for app_name, requested_app_fields in parsed_fields.items():
        model = all_models[app_name]
        rows = db.session.query(model).filter(model.org_id == org_id, model.host_id.in_(host_ids)).all()

        for row in rows:
            serialized = row.serialize()
            filtered_data = _filter_app_data_fields(serialized, requested_app_fields)
            result[str(row.host_id)][app_name] = filtered_data

    return result


def _build_host_view_response(
    total,
    page,
    per_page,
    host_list,
    fields=None,
    additional_fields=(),
    system_profile_fields=None,
    allowed_apps=None,
):
    """Build the response for the hosts-view endpoint."""
    identity = get_current_identity()
    staleness = get_staleness_obj(identity.org_id)

    host_ids = [host.id for host in host_list]
    app_data_map = _fetch_app_data_for_hosts(host_ids, identity.org_id, fields, allowed_apps=allowed_apps)

    results = []
    for host in host_list:
        host_data = serialize_host(host, staleness, False, additional_fields, system_profile_fields)
        host_data["app_data"] = app_data_map.get(str(host.id), {})
        results.append(host_data)

    response = {
        "total": total,
        "count": len(results),
        "page": page,
        "per_page": per_page,
        "results": results,
    }

    if allowed_apps is not None:
        all_apps = set(get_app_data_models().keys())
        response["denied_services"] = sorted(all_apps - allowed_apps)

    return response


@api_operation
@access(KesselResourceTypes.HOST.view)
@metrics.api_request_time.time()
def get_host_views(  # noqa: PLR0913, PLR0917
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
    workspace_name=None,
    workspace_id=None,
    branch_id=None,  # noqa: ARG001
    page=1,
    per_page=50,
    order_by=None,
    order_how=None,
    staleness=None,
    tags=None,
    registered_with=None,
    system_type=None,
    recommendation_severity=None,
    incident_status=None,
    cve_severity=None,
    known_exploit=None,
    security_rule=None,
    installable_advisory_type=None,
    template=None,
    last_scan_result=None,
    last_scan_start=None,
    last_scan_end=None,
    policy_assignment=None,
    compliance_last_scan_start=None,
    compliance_last_scan_end=None,
    filter=None,
    fields=None,
    rbac_filter=None,
):
    """
    Get hosts with aggregated application data.

    Returns host information combined with app_data from:
    - Advisor (recommendations, incidents)
    - Vulnerability (CVE counts)
    - Patch (installable advisories)
    - Remediations (remediation plans)
    - Compliance (policies, last scan)
    - Malware (detection status)
    - Image Builder (image info)

    The `fields` parameter controls both system_profile and application data:
    - fields[system_profile]=arch,host_type → return specific SP fields
    - fields[advisor]=recommendations,incidents → specific app_data fields only
    - No fields parameter → all app_data included, no system_profile (default)

    The `filter` parameter supports both system_profile and application data:
    - filter[system_profile][host_type][eq]=edge → filter by SP fields
    - filter[vulnerability][critical_cves][gte]=1 → filter by app_data fields

    Supports sorting by app data fields using the format "app:field"
    (e.g., "vulnerability:critical_cves", "advisor:recommendations").
    """
    # A string query parameter keeps the last repeated value. template is single-select,
    # so two values are a bad request rather than a silent choice.
    if len(flask.request.args.getlist("template")) > 1:
        flask.abort(HTTPStatus.BAD_REQUEST, "template accepts a single value")
    for single_value_param in (
        "last_scan_start",
        "last_scan_end",
        "compliance_last_scan_start",
        "compliance_last_scan_end",
    ):
        if len(flask.request.args.getlist(single_value_param)) > 1:
            flask.abort(HTTPStatus.BAD_REQUEST, f"{single_value_param} accepts a single value")

    total = 0
    host_list = ()

    # Per-service RBAC: determine which app_data services the user can access
    allowed_apps = get_allowed_app_services()
    known_apps = set(get_app_data_models().keys())
    _validate_sort_authorization(order_by, allowed_apps)
    _validate_filter_authorization(filter, allowed_apps, known_apps)
    _validate_advisor_filter_authorization(recommendation_severity, incident_status, allowed_apps)
    _validate_vulnerability_filter_authorization(cve_severity, known_exploit, security_rule, allowed_apps)
    _validate_patch_filter_authorization(installable_advisory_type, template, allowed_apps)
    _validate_malware_filter_authorization(last_scan_result, last_scan_start, last_scan_end, allowed_apps)
    _validate_compliance_filter_authorization(
        policy_assignment, compliance_last_scan_start, compliance_last_scan_end, allowed_apps
    )

    # Extract system_profile fields for the DB query layer; the rest is for app_data
    sp_fields = {"system_profile": fields["system_profile"]} if fields and "system_profile" in fields else None

    try:
        host_list, total, additional_fields, system_profile_fields = get_host_list_for_views(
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
                recommendation_severity=recommendation_severity,
                incident_status=incident_status,
                cve_severity=cve_severity,
                known_exploit=known_exploit,
                security_rule=security_rule,
                installable_advisory_type=installable_advisory_type,
                template=template,
                last_scan_result=last_scan_result,
                last_scan_start=last_scan_start,
                last_scan_end=last_scan_end,
                policy_assignment=policy_assignment,
                compliance_last_scan_start=compliance_last_scan_start,
                compliance_last_scan_end=compliance_last_scan_end,
                query_filter=filter,
                rbac_filter=rbac_filter,
            ),
            HostListOptions(
                page=page,
                per_page=per_page,
                order_by=order_by,
                order_how=order_how,
                fields=sp_fields,
            ),
        )
    except ValueError as e:
        log_get_host_list_failed(logger)
        flask.abort(400, str(e))

    json_data = _build_host_view_response(
        total,
        page,
        per_page,
        host_list,
        fields,
        additional_fields,
        system_profile_fields,
        allowed_apps=allowed_apps,
    )

    return flask_json_response(json_data)
