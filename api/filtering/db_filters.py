from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any
from uuid import UUID

from dateutil import parser
from flask_sqlalchemy.query import Query
from sqlalchemy import DateTime
from sqlalchemy import and_
from sqlalchemy import func
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy.sql.expression import ColumnElement

from api.filtering.db_app_data_filters import build_app_data_filters
from api.filtering.db_custom_filters import build_system_profile_filter
from api.filtering.filtering_common import escape_ilike_value
from api.filtering.query_params import HostFilters
from api.staleness_query import get_staleness_obj
from app.auth.forwarded_identity import get_satellite_forwarded_identity
from app.auth.identity import Identity
from app.auth.identity import IdentityType
from app.config import ALL_STALENESS_STATES
from app.config import DEFAULT_INSIGHTS_ID
from app.culling import Conditions
from app.exceptions import ValidationException
from app.logging import get_logger
from app.models import OLD_TO_NEW_REPORTER_MAP
from app.models import Group
from app.models import Host
from app.models import HostGroupAssoc
from app.models import db
from app.models.constants import WORKLOADS_FIELDS
from app.models.constants import SystemType
from app.models.host_app_data import HostAppDataCompliance
from app.models.host_app_data import HostAppDataMalware
from app.models.host_app_data import HostAppDataPatch
from app.models.host_app_data import HostAppDataVulnerability
from app.models.host_app_data import get_app_data_models
from app.models.system_profile_dynamic import HostDynamicSystemProfile
from app.models.system_profile_static import HostStaticSystemProfile
from app.serialization import serialize_staleness_to_dict
from app.staleness_states import CANONICAL_STATES
from app.staleness_states import HostStalenessStatesDbFilters
from app.utils import Tag

__all__ = (
    "query_filters",
    "host_id_list_filter",
    "rbac_permissions_filter",
    "stale_timestamp_filter",
    "staleness_to_conditions",
    "update_query_for_owner_id",
    "hosts_field_filter",
)

logger = get_logger(__name__)
DEFAULT_STALENESS_VALUES = ["not_culled"]

# Order-by fields that require a join to HostStaticSystemProfile
ORDER_BY_STATIC_PROFILE_FIELDS = {"operating_system"}


# Cache the column names from system profile tables for performance
_DYNAMIC_PROFILE_FIELDS = None
_STATIC_PROFILE_FIELDS = None


def _get_system_profile_fields():
    """Get the field names from system profile tables by introspecting the models."""
    global _DYNAMIC_PROFILE_FIELDS, _STATIC_PROFILE_FIELDS

    if _DYNAMIC_PROFILE_FIELDS is None:
        # Get column names from HostDynamicSystemProfile (excluding primary keys)
        _DYNAMIC_PROFILE_FIELDS = {
            col.name for col in HostDynamicSystemProfile.__table__.columns if col.name not in ("org_id", "host_id")
        }

    if _STATIC_PROFILE_FIELDS is None:
        # Get column names from HostStaticSystemProfile (excluding primary keys)
        _STATIC_PROFILE_FIELDS = {
            col.name for col in HostStaticSystemProfile.__table__.columns if col.name not in ("org_id", "host_id")
        }

    return _DYNAMIC_PROFILE_FIELDS, _STATIC_PROFILE_FIELDS


def _extract_filter_fields(filter_dict):
    """Extract all field names from a nested filter dictionary."""
    if not filter_dict:
        return set()

    fields = set()
    for key, value in filter_dict.items():
        # Add the top-level key
        fields.add(key)
        # If the value is a dict with nested structure, recurse
        if isinstance(value, dict):
            fields.update(_extract_filter_fields(value))

    return fields


def _needs_system_profile_joins(filter, order_by):
    """
    Dynamically determine if system profile table joins are needed based on
    which fields are being filtered or sorted.

    Returns: (needs_static_join, needs_dynamic_join)
    """
    # Ordering by specific fields may require joins even without filters
    requires_static_for_order = order_by in ORDER_BY_STATIC_PROFILE_FIELDS
    if not filter:
        return requires_static_for_order, False

    dynamic_fields, static_fields = _get_system_profile_fields()
    filter_fields = _extract_filter_fields(filter)

    # Handle workloads fields (temporary) — only needed until we stop supporting the old filter paths
    if filter_fields & WORKLOADS_FIELDS:
        filter_fields.add("workloads")

    needs_static = bool(filter_fields & static_fields) or requires_static_for_order
    # Workloads filters are self-contained EXISTS subqueries — no dynamic join needed for them
    needs_dynamic = bool((filter_fields & dynamic_fields) - {"workloads"})

    return needs_static, needs_dynamic


# ALL system types now use Host.host_type directly
# The trigger intelligently derives 'bootc' or 'conventional' from bootc_status
SYSTEM_TYPE_FILTERS: dict[str, Any] = {
    SystemType.CONVENTIONAL.value: Host.host_type == SystemType.CONVENTIONAL.value,
    SystemType.BOOTC.value: Host.host_type == SystemType.BOOTC.value,
    SystemType.EDGE.value: Host.host_type == SystemType.EDGE.value,
    SystemType.CLUSTER.value: Host.host_type == SystemType.CLUSTER.value,
}


def hosts_field_filter(name: str, value, case_insensitive: bool = False) -> list:
    """Builds a database filter for a Host model attribute."""
    try:
        field = getattr(Host, name)
    except AttributeError as e:
        raise ValidationException(f"Filter key '{name}' is invalid.") from e

    final_value = value.lower() if case_insensitive else value

    expression = func.lower(field) if case_insensitive else field
    return [expression == final_value]


def _display_name_filter(display_name: str) -> list:
    return [Host.display_name.ilike(f"%{escape_ilike_value(display_name)}%")]


def _tags_filter(string_tags: list[str]) -> list:
    tags_by_identity = defaultdict(list)

    for string_tag in string_tags:
        tag = Tag.from_string(string_tag)
        tags_by_identity[(tag.namespace, tag.key)].append(tag)

    return [
        or_(*(Host.tags.contains(Tag.create_nested_from_tags([tag])) for tag in tags))
        for tags in tags_by_identity.values()
    ]


def _group_names_filter(group_name_list: list) -> list:
    _query_filter: list = []
    group_name_list_lower = [group_name.lower() for group_name in group_name_list]
    if len(group_name_list) > 0:
        group_filters = [func.lower(Group.name).in_(group_name_list_lower)]
        if "" in group_name_list:
            group_filters += [or_(HostGroupAssoc.group_id.is_(None), Group.ungrouped.is_(True))]

        _query_filter += (or_(*group_filters),)

    return _query_filter


def _group_ids_filter(group_id_list: list) -> list:
    _query_filter = []
    if len(group_id_list) > 0:
        group_filters = [HostGroupAssoc.group_id.in_(group_id_list)]
        if None in group_id_list:
            group_filters += [or_(HostGroupAssoc.group_id.is_(None), Group.ungrouped.is_(True))]

        _query_filter += [or_(*group_filters)]

    return _query_filter


def stale_timestamp_filter(gt=None, lte=None):
    filters = []
    if lte is None:
        lte = datetime.now(UTC)
    filters.append(Host.last_check_in <= lte)
    if gt:
        filters.append(Host.last_check_in > gt)
    return and_(*filters)


def _stale_timestamp_per_reporter_filter(
    reporter: str,
    staleness_config: dict | None = None,
    gt: datetime | None = None,
    lte: datetime | None = None,
) -> ColumnElement:
    """
    Filter hosts by reporter staleness.

    Expects each reporter value as an ISO 8601 string in JSONB
    (``{"reporter": "<ISO last_check_in>"}`` per key).
    Uses ``jsonb_typeof`` so non-string values do not match culled / range logic.

    Args:
        reporter: Reporter name to filter by (required, can start with '!' for negation)
        gt: Filter for timestamps greater than this value
        lte: Filter for timestamps less than or equal to this value
        staleness_config: Staleness configuration dict containing conventional_time_to_delete

    Returns:
        SQLAlchemy filter expression
    """
    non_negative_reporter = reporter.replace("!", "")
    reporter_list = [non_negative_reporter]
    if non_negative_reporter in OLD_TO_NEW_REPORTER_MAP.keys():
        reporter_list.extend(OLD_TO_NEW_REPORTER_MAP[non_negative_reporter])

    current_time = datetime.now(UTC)
    culled_seconds = staleness_config.get("conventional_time_to_delete", 0) if staleness_config else 0
    culled_interval = timedelta(seconds=culled_seconds)

    if reporter.startswith("!"):
        # Negation: exclude hosts with this reporter (or culled)
        time_filter_ = stale_timestamp_filter(gt=gt, lte=lte)
        and_conditions = []

        for rep in reporter_list:
            reporter_culled = and_(
                func.jsonb_typeof(Host.per_reporter_staleness[rep]) == "string",
                Host.per_reporter_staleness[rep].astext.cast(DateTime) + culled_interval < current_time,
            )

            rep_condition = or_(
                not_(Host.reporters.contains([rep])),
                reporter_culled,
            )
            and_conditions.append(rep_condition)

        return and_(and_(*and_conditions), time_filter_)
    else:
        # Positive: include hosts with this reporter (not culled)
        or_filter = []
        for rep in reporter_list:
            conditions = [Host.reporters.contains([rep])]

            reporter_not_culled = and_(
                func.jsonb_typeof(Host.per_reporter_staleness[rep]) == "string",
                Host.per_reporter_staleness[rep].astext.cast(DateTime) + culled_interval >= current_time,
            )

            conditions.append(reporter_not_culled)

            if gt:
                conditions.append(
                    and_(
                        func.jsonb_typeof(Host.per_reporter_staleness[rep]) == "string",
                        Host.per_reporter_staleness[rep].astext.cast(DateTime) > gt,
                    )
                )

            if lte:
                conditions.append(
                    and_(
                        func.jsonb_typeof(Host.per_reporter_staleness[rep]) == "string",
                        Host.per_reporter_staleness[rep].astext.cast(DateTime) <= lte,
                    )
                )

            or_filter.append(and_(*conditions))

        return or_(*or_filter)


def per_reporter_staleness_filter(staleness, reporter, org_id):
    staleness_obj = serialize_staleness_to_dict(get_staleness_obj(org_id))
    conditions = or_(
        *staleness_to_conditions(
            staleness_obj,
            staleness,
            lambda gt, lte: _stale_timestamp_per_reporter_filter(
                reporter=reporter, staleness_config=staleness_obj, gt=gt, lte=lte
            ),
        )
    )
    return [conditions]


def _staleness_filter(staleness: list[str], org_id: str) -> list:
    staleness_obj = serialize_staleness_to_dict(get_staleness_obj(org_id))
    host_staleness_states_filters = HostStalenessStatesDbFilters(staleness_obj)
    if staleness == ["unknown"]:
        # "unknown" filter should be ignored, but shouldn't return culled hosts
        return [not_(host_staleness_states_filters.culled())]

    recognized_states = [state for state in staleness if state != "unknown"]
    if staleness and not recognized_states:
        return [not_(host_staleness_states_filters.culled())]

    # Expand "not_culled" into its constituent canonical states so that
    # combined_filter can merge them with any other requested states.
    expanded: list[str] = []
    for s in recognized_states:
        if s == "not_culled":
            expanded.extend(["fresh", "stale", "stale_warning"])
        else:
            expanded.append(s)
    # Deduplicate while preserving order
    expanded = list(dict.fromkeys(expanded))

    return [host_staleness_states_filters.combined_filter(expanded)]


def staleness_to_conditions(
    staleness: dict,
    staleness_states: list[str] | tuple[str, ...],
    timestamp_filter_func: Callable[..., Any],
):
    condition = Conditions(staleness)
    filtered_states = [state for state in staleness_states if state != "unknown"]

    present_standard = [s for s in CANONICAL_STATES if s in filtered_states]
    other_states = [s for s in dict.fromkeys(filtered_states) if s not in CANONICAL_STATES]

    indices = [CANONICAL_STATES.index(s) for s in present_standard]
    runs: list[list[int]] = []
    for idx in indices:
        if not runs or idx != runs[-1][-1] + 1:
            runs.append([idx])
        else:
            runs[-1].append(idx)

    for run in runs:
        newest_state = CANONICAL_STATES[run[0]]
        oldest_state = CANONICAL_STATES[run[-1]]
        gt = getattr(condition, oldest_state)()[0]
        lte = getattr(condition, newest_state)()[1]
        yield timestamp_filter_func(gt, lte)

    for state in other_states:
        yield timestamp_filter_func(*getattr(condition, state)())


def find_stale_host_in_window(staleness, last_run_secs, job_start_time):
    logger.debug("finding hosts that went stale in the last %s seconds", last_run_secs)
    end_date = job_start_time
    stale_timestamp = end_date - timedelta(seconds=staleness["conventional_time_to_stale"])
    return (
        stale_timestamp_filter(
            stale_timestamp - timedelta(seconds=last_run_secs),
            stale_timestamp,
        ),
    )


def _registered_with_filter(registered_with: list[str], org_id: str, staleness: list[str] | None = None) -> list:
    _query_filter: list = []
    if not registered_with:
        return _query_filter
    reg_with_copy = deepcopy(registered_with)
    if "insights" in registered_with:
        _query_filter.append(Host.insights_id != DEFAULT_INSIGHTS_ID)
        reg_with_copy.remove("insights")
    if not reg_with_copy:
        return _query_filter

    # Get the per_report_staleness check_in value for the reporter
    # and build the filter based on it
    # If staleness is provided, use it to filter by per-reporter staleness state
    # Otherwise, default to "not_culled" to only exclude culled reporters
    staleness_states = staleness if staleness is not None else DEFAULT_STALENESS_VALUES
    for reporter in reg_with_copy:
        prs_item = per_reporter_staleness_filter(staleness_states, reporter, org_id)

        for n_items in prs_item:
            _query_filter.append(n_items)
    return [or_(*_query_filter)]


def _build_filter(filter: dict) -> tuple[list, set]:
    query_filters: list = []
    app_models_to_join: set = set()

    if filter:
        app_data_models = get_app_data_models()
        app_filter_dict = {}
        for key in filter:
            if key == "system_profile":
                query_filters += build_system_profile_filter(filter["system_profile"])
            elif key in app_data_models:
                app_filter_dict[key] = filter[key]
            else:
                raise ValidationException(f"Invalid filter key '{key}'")
        if app_filter_dict:
            app_filters, app_models_to_join = build_app_data_filters(app_filter_dict)
            query_filters += app_filters

    return query_filters, app_models_to_join


def validate_filter_structure(filter_dict: dict) -> None:
    """Validate filter structure without returning query artifacts.

    Raises ValidationException for invalid namespaces, fields, or operators.
    """
    _build_filter(filter_dict)


def _hostname_or_id_filter(hostname_or_id: str) -> tuple:
    wildcard_id = f"%{escape_ilike_value(hostname_or_id)}%"
    filter_list = [
        Host.display_name.ilike(wildcard_id),
        Host.fqdn.ilike(wildcard_id),
    ]

    try:
        UUID(hostname_or_id)
        host_id = hostname_or_id
        filter_list.append(Host.id == host_id)
        logger.debug("Adding id (uuid) to the filter list")
    except Exception:
        # Do not filter using the id
        logger.debug("The hostname (%s) could not be converted into a UUID", hostname_or_id, exc_info=True)

    return (or_(*filter_list),)


def _modified_on_filter(updated_start: str | None, updated_end: str | None) -> list:
    modified_on_filter = []
    updated_start_date = parser.isoparse(updated_start) if updated_start else None
    updated_end_date = parser.isoparse(updated_end) if updated_end else None

    if updated_start_date and updated_end_date and updated_start_date > updated_end_date:
        raise ValueError("updated_start cannot be after updated_end.")

    if updated_start_date and updated_start_date.year > 1970:
        modified_on_filter += [Host.modified_on >= updated_start_date]
    if updated_end_date and updated_end_date.year > 1970:
        modified_on_filter += [Host.modified_on <= updated_end_date]

    return [and_(*modified_on_filter)] if modified_on_filter else []


def _last_check_in_filter(last_check_in_start: str | None, last_check_in_end: str | None) -> list:
    last_check_in_filter = []
    last_check_in_start_date = parser.isoparse(last_check_in_start) if last_check_in_start else None
    last_check_in_end_date = parser.isoparse(last_check_in_end) if last_check_in_end else None

    if last_check_in_start_date and last_check_in_end_date and last_check_in_start_date > last_check_in_end_date:
        raise ValueError("last_check_in_start cannot be after last_check_in_end.")

    if last_check_in_start_date and last_check_in_start_date.year > 1970:
        last_check_in_filter += [Host.last_check_in >= last_check_in_start_date]
    if last_check_in_end_date and last_check_in_end_date.year > 1970:
        last_check_in_filter += [Host.last_check_in <= last_check_in_end_date]

    return [and_(*last_check_in_filter)] if last_check_in_filter else []


def host_id_list_filter(host_id_list: list[str], org_id: str) -> list:
    all_filters = [Host.id.in_(host_id_list)]
    all_filters += _staleness_filter(ALL_STALENESS_STATES, org_id)
    return all_filters


def rbac_permissions_filter(rbac_filter: dict) -> list:
    _query_filter = []
    if rbac_filter and "groups" in rbac_filter:
        _query_filter = _group_ids_filter(rbac_filter["groups"])

    return _query_filter


def _is_table_already_joined(query: Query, model) -> bool:
    """
    Check if a model's table is already part of the query's FROM clause.
    Recursively checks all tables and joins in the query.

    Args:
        query: SQLAlchemy Query object
        model: SQLAlchemy model class

    Returns:
        True if the model's table is already joined, False otherwise
    """
    table_name = model.__table__.name

    def check_from_clause(from_clause):
        if hasattr(from_clause, "name") and from_clause.name == table_name:
            return True
        if hasattr(from_clause, "left") and check_from_clause(from_clause.left):
            return True
        return hasattr(from_clause, "right") and check_from_clause(from_clause.right)

    stmt = query.statement if hasattr(query, "statement") else query
    if hasattr(stmt, "get_final_froms"):
        froms = stmt.get_final_froms()
    else:
        return False

    return any(check_from_clause(from_clause) for from_clause in froms)


def update_query_for_owner_id(identity: Identity, query: Query) -> Query:
    # kafka based requests have dummy identity for working around the identity requirement for CRUD operations
    if identity:
        logger.debug("identity auth type: %s", identity.auth_type)
        if identity.identity_type == IdentityType.SYSTEM:
            # Check if HostStaticSystemProfile is already joined to avoid duplicate joins
            if not _is_table_already_joined(query, HostStaticSystemProfile):
                query = query.join(HostStaticSystemProfile, isouter=True)

            query = query.filter(HostStaticSystemProfile.owner_id == identity.system["cn"])

            forwarded_identity = get_satellite_forwarded_identity(identity)
            if forwarded_identity is not None:
                query = query.filter(Host.subscription_manager_id == forwarded_identity)

            return query
    return query


def _system_type_filter(filters: list[str]) -> list:
    invalid = set(filters) - SYSTEM_TYPE_FILTERS.keys()
    if invalid:
        raise ValidationException(f"Invalid system_type: {invalid.pop()}")
    return [or_(*(SYSTEM_TYPE_FILTERS[f] for f in filters))]


_ADVISOR_SEVERITY_COLUMNS = ("critical", "important", "moderate", "low")


def _advisor_filter(
    recommendation_severity: list[str] | None,
    incident_status: list[str] | None,
) -> tuple[list, type]:
    """Build filters for recommendation_severity and incident_status params.

    Values within each param are OR. The two params are AND when both are set.
    not_analyzed is the absence of an advisor row (host_id IS NULL), not a column.
    present is incidents > 0. not_present is a published row with incidents == 0.

    Returns:
        (list of SQLAlchemy filter expressions, HostAppDataAdvisor model class)
    """
    from app.models.host_app_data import HostAppDataAdvisor

    filters = []

    if recommendation_severity:
        severity_conditions = []
        for severity in recommendation_severity:
            if severity == "not_analyzed":
                severity_conditions.append(HostAppDataAdvisor.host_id.is_(None))
            elif severity in _ADVISOR_SEVERITY_COLUMNS:
                severity_conditions.append(getattr(HostAppDataAdvisor, severity) > 0)
        if severity_conditions:
            filters.append(or_(*severity_conditions))

    if incident_status:
        incident_conditions = []
        for status in incident_status:
            if status == "present":
                incident_conditions.append(HostAppDataAdvisor.incidents > 0)
            elif status == "not_present":
                incident_conditions.append(HostAppDataAdvisor.incidents == 0)
            elif status == "not_analyzed":
                incident_conditions.append(HostAppDataAdvisor.host_id.is_(None))
        if incident_conditions:
            filters.append(or_(*incident_conditions))

    return filters, HostAppDataAdvisor


_CVE_SEVERITY_TO_COLUMN = {
    "critical": "critical_cves",
    "important": "important_cves",
    "moderate": "moderate_cves",
    "low": "low_cves",
}


def _vulnerability_count_conditions(values: list[str], column) -> list:
    """OR together present, not_present, and not_evaluated for one Vulnerability count."""
    conditions = []
    for value in values:
        if value == "present":
            conditions.append(column > 0)
        elif value == "not_present":
            conditions.append(column == 0)
        elif value == "not_evaluated":
            conditions.append(HostAppDataVulnerability.host_id.is_(None))
    return conditions


def _vulnerability_filter(
    cve_severity: list[str] | None,
    known_exploit: list[str] | None,
    security_rule: list[str] | None,
) -> tuple[list, type]:
    """Build filters for cve_severity, known_exploit, and security_rule params.

    Values within each param are OR. The three params are AND when more than one is set.
    not_evaluated is the absence of a vulnerability row (host_id IS NULL), not a column.
    present is the count > 0. not_present is a published row with the count == 0.

    Returns:
        (list of SQLAlchemy filter expressions, HostAppDataVulnerability model class)
    """
    filters = []

    if cve_severity:
        severity_conditions = []
        for severity in cve_severity:
            if severity == "not_evaluated":
                severity_conditions.append(HostAppDataVulnerability.host_id.is_(None))
            elif severity in _CVE_SEVERITY_TO_COLUMN:
                severity_conditions.append(getattr(HostAppDataVulnerability, _CVE_SEVERITY_TO_COLUMN[severity]) > 0)
        if severity_conditions:
            filters.append(or_(*severity_conditions))

    if known_exploit:
        exploit_conditions = _vulnerability_count_conditions(
            known_exploit, HostAppDataVulnerability.cves_with_known_exploits
        )
        if exploit_conditions:
            filters.append(or_(*exploit_conditions))

    if security_rule:
        rule_conditions = _vulnerability_count_conditions(
            security_rule, HostAppDataVulnerability.cves_with_security_rules
        )
        if rule_conditions:
            filters.append(or_(*rule_conditions))

    return filters, HostAppDataVulnerability


_INSTALLABLE_ADVISORY_COLUMNS = {
    "security": "advisories_rhsa_installable",
    "bugfix": "advisories_rhba_installable",
    "enhancement": "advisories_rhea_installable",
    "other": "advisories_other_installable",
}


def _patch_filter(
    installable_advisory_type: list[str] | None,
    template: str | None,
) -> tuple[list, type]:
    """Build filters for installable_advisory_type and template params.

    Advisory values are OR. template is a single value. The two params are AND when both are set.
    not_evaluated is the absence of a patch row (host_id IS NULL), not a column.
    A type matches when its installable count is greater than 0.
    present is template_uuid set. not_present is a published row with template_uuid null.

    Returns:
        (list of SQLAlchemy filter expressions, HostAppDataPatch model class)
    """
    filters = []

    if installable_advisory_type:
        advisory_conditions = []
        for advisory_type in installable_advisory_type:
            if advisory_type == "not_evaluated":
                advisory_conditions.append(HostAppDataPatch.host_id.is_(None))
            elif advisory_type in _INSTALLABLE_ADVISORY_COLUMNS:
                column = getattr(HostAppDataPatch, _INSTALLABLE_ADVISORY_COLUMNS[advisory_type])
                advisory_conditions.append(column > 0)
        if advisory_conditions:
            filters.append(or_(*advisory_conditions))

    if template == "present":
        filters.append(HostAppDataPatch.template_uuid.isnot(None))
    elif template == "not_present":
        filters.append(and_(HostAppDataPatch.host_id.isnot(None), HostAppDataPatch.template_uuid.is_(None)))

    return filters, HostAppDataPatch


# last_status values published by malware-detection (see RHINENG-23485 / RHINENG-34542).
MALWARE_STATUS_MATCHED = "Matched"
MALWARE_STATUS_NOT_MATCHED = "Not Matched"


def _malware_filter(
    last_scan_result: list[str] | None,
    last_scan_start: str | None,
    last_scan_end: str | None,
) -> tuple[list, type]:
    """Build filters for last_scan_result and the last_scan time bounds.

    Result values are OR. The time bounds are AND with the result when both are set.
    present is a recorded scan whose result matched (last_status 'Matched' with a last_scan).
    not_present is a recorded scan whose result did not match (last_status 'Not Matched' with a
    last_scan); last_matches may still be > 0 from unreviewed earlier hits.
    not_scanned is the absence of a malware row (host_id IS NULL).
    A malware row with no last_scan (the RHINENG-34542 fallback) matches none of present,
    not_present, or not_scanned.
    A null last_scan matches neither time bound.

    Returns:
        (list of SQLAlchemy filter expressions, HostAppDataMalware model class)
    """
    filters = []

    if last_scan_result:
        result_conditions = []
        for result in last_scan_result:
            if result == "present":
                result_conditions.append(
                    and_(
                        HostAppDataMalware.last_status == MALWARE_STATUS_MATCHED,
                        HostAppDataMalware.last_scan.isnot(None),
                    )
                )
            elif result == "not_present":
                result_conditions.append(
                    and_(
                        HostAppDataMalware.last_status == MALWARE_STATUS_NOT_MATCHED,
                        HostAppDataMalware.last_scan.isnot(None),
                    )
                )
            elif result == "not_scanned":
                result_conditions.append(HostAppDataMalware.host_id.is_(None))
        if result_conditions:
            filters.append(or_(*result_conditions))

    start = parser.isoparse(last_scan_start) if last_scan_start else None
    end = parser.isoparse(last_scan_end) if last_scan_end else None
    if start and end and start > end:
        raise ValueError("last_scan_start cannot be after last_scan_end.")

    scan_bounds = []
    if start and start.year > 1970:
        scan_bounds.append(HostAppDataMalware.last_scan >= start)
    if end and end.year > 1970:
        scan_bounds.append(HostAppDataMalware.last_scan <= end)
    if scan_bounds:
        filters.append(and_(*scan_bounds))

    return filters, HostAppDataMalware


def _compliance_filter(
    policy_assignment: list[str] | None,
    compliance_last_scan_start: str | None,
    compliance_last_scan_end: str | None,
) -> tuple[list, type]:
    """Build filters for Compliance policy assignment and last_scan time bounds.

    Assignment values are OR. The time bounds are AND with the assignment when both are set.
    Compliance publishes policies as a list: assigned is at least one item, not_assigned is exactly [].
    A host with no compliance row matches neither. A null last_scan matches neither time bound.

    Returns:
        (list of SQLAlchemy filter expressions, HostAppDataCompliance model class)
    """
    filters = []

    if policy_assignment:
        assignment_conditions = []
        for assignment in policy_assignment:
            if assignment == "assigned":
                assignment_conditions.append(HostAppDataCompliance.policies_count > 0)
            elif assignment == "not_assigned":
                # Match an empty list. policies_count is also 0 when the column is unset,
                # so an unset value must not count as not_assigned.
                assignment_conditions.append(
                    and_(
                        HostAppDataCompliance.policies.isnot(None),
                        func.jsonb_array_length(HostAppDataCompliance.policies) == 0,
                    )
                )
        if assignment_conditions:
            filters.append(or_(*assignment_conditions))

    start = parser.isoparse(compliance_last_scan_start) if compliance_last_scan_start else None
    end = parser.isoparse(compliance_last_scan_end) if compliance_last_scan_end else None
    if start and end and start > end:
        raise ValueError("compliance_last_scan_start cannot be after compliance_last_scan_end.")

    scan_bounds = []
    if start and start.year > 1970:
        scan_bounds.append(HostAppDataCompliance.last_scan >= start)
    if end and end.year > 1970:
        scan_bounds.append(HostAppDataCompliance.last_scan <= end)
    if scan_bounds:
        filters.append(and_(*scan_bounds))

    return filters, HostAppDataCompliance


def query_filters(
    filters: HostFilters | None = None,
    *,
    order_by: str | None = None,
    identity=None,
    join_static_profile: bool = False,
    join_dynamic_profile: bool = False,
) -> tuple[list, Query]:
    filters = filters or HostFilters()
    if identity is None:
        raise ValueError("An identity is required to build host filters.")

    fqdn = filters.fqdn
    display_name = filters.display_name
    hostname_or_id = filters.hostname_or_id
    insights_id = filters.insights_id
    subscription_manager_id = filters.subscription_manager_id
    provider_id = filters.provider_id
    provider_type = filters.provider_type
    updated_start = filters.updated_start
    updated_end = filters.updated_end
    last_check_in_start = filters.last_check_in_start
    last_check_in_end = filters.last_check_in_end
    group_name = filters.group_name
    group_ids = filters.group_ids
    tags = filters.tags
    staleness = filters.staleness
    registered_with = filters.registered_with
    system_type = filters.system_type
    query_filter = filters.query_filter
    rbac_filter = filters.rbac_filter
    recommendation_severity = filters.recommendation_severity
    incident_status = filters.incident_status
    cve_severity = filters.cve_severity
    known_exploit = filters.known_exploit
    security_rule = filters.security_rule
    installable_advisory_type = filters.installable_advisory_type
    template = filters.template
    last_scan_result = filters.last_scan_result
    last_scan_start = filters.last_scan_start
    last_scan_end = filters.last_scan_end
    policy_assignment = filters.policy_assignment
    compliance_last_scan_start = filters.compliance_last_scan_start
    compliance_last_scan_end = filters.compliance_last_scan_end

    num_ids = sum(bool(id_param) for id_param in [fqdn, display_name, hostname_or_id, insights_id])
    if num_ids > 1:
        raise ValidationException(
            "Only one of [fqdn, display_name, hostname_or_id, insights_id] may be provided at a time."
        )

    app_data_models_to_join = set[Any]()

    filter_expressions = []
    if fqdn:
        filter_expressions += hosts_field_filter("fqdn", fqdn, True)
    elif display_name:
        filter_expressions += _display_name_filter(display_name)
    elif hostname_or_id:
        filter_expressions += _hostname_or_id_filter(hostname_or_id)
    elif insights_id:
        filter_expressions += hosts_field_filter("insights_id", insights_id.lower())
    elif subscription_manager_id:
        filter_expressions += hosts_field_filter("subscription_manager_id", subscription_manager_id.lower())

    if system_type:
        filter_expressions += _system_type_filter(system_type)
    if provider_id:
        filter_expressions += hosts_field_filter("provider_id", provider_id, True)
    if provider_type:
        filter_expressions += hosts_field_filter("provider_type", provider_type)
    if updated_start or updated_end:
        filter_expressions += _modified_on_filter(updated_start, updated_end)
    if last_check_in_start or last_check_in_end:
        filter_expressions += _last_check_in_filter(last_check_in_start, last_check_in_end)
    if group_ids:
        filter_expressions += _group_ids_filter(group_ids)
    if group_name:
        filter_expressions += _group_names_filter(group_name)
    if tags:
        filter_expressions += _tags_filter(tags)
    if query_filter:
        filter_exprs, app_data_models_to_join = _build_filter(query_filter)
        filter_expressions += filter_exprs
    if staleness:
        filter_expressions += _staleness_filter(staleness, identity.org_id)
    if registered_with:
        filter_expressions += _registered_with_filter(registered_with, identity.org_id)
    if rbac_filter:
        filter_expressions += rbac_permissions_filter(rbac_filter)

    if recommendation_severity or incident_status:
        severity_incident_filters, advisor_model = _advisor_filter(recommendation_severity, incident_status)
        filter_expressions += severity_incident_filters
        app_data_models_to_join.add(advisor_model)

    if cve_severity or known_exploit or security_rule:
        vuln_filters, vuln_model = _vulnerability_filter(cve_severity, known_exploit, security_rule)
        filter_expressions += vuln_filters
        app_data_models_to_join.add(vuln_model)

    if installable_advisory_type or template:
        patch_filters, patch_model = _patch_filter(installable_advisory_type, template)
        filter_expressions += patch_filters
        app_data_models_to_join.add(patch_model)

    if last_scan_result or last_scan_start or last_scan_end:
        malware_filters, malware_model = _malware_filter(last_scan_result, last_scan_start, last_scan_end)
        filter_expressions += malware_filters
        app_data_models_to_join.add(malware_model)

    if policy_assignment or compliance_last_scan_start or compliance_last_scan_end:
        compliance_filters, compliance_model = _compliance_filter(
            policy_assignment, compliance_last_scan_start, compliance_last_scan_end
        )
        filter_expressions += compliance_filters
        app_data_models_to_join.add(compliance_model)

    filter_expressions = [and_(Host.org_id == identity.org_id, *filter_expressions)]

    # Dynamically determine if we need system profile joins based on filtering and ordering
    needs_static_join, needs_dynamic_join = _needs_system_profile_joins(query_filter, order_by)
    # Allow explicit join requests to override dynamic detection
    needs_static_join = needs_static_join or join_static_profile
    needs_dynamic_join = needs_dynamic_join or join_dynamic_profile

    query_base = db.session.query(Host)

    # Determine base query - start with Host and add group joins if needed
    if group_name or group_ids or rbac_filter or order_by == "group_name":
        query_base = query_base.outerjoin(HostGroupAssoc).outerjoin(Group)

    # Add system profile joins if needed (dynamic detection or explicit request)
    if needs_static_join:
        query_base = query_base.outerjoin(HostStaticSystemProfile)
    if needs_dynamic_join:
        query_base = query_base.outerjoin(HostDynamicSystemProfile)

    # Add app data joins for filtering (only the apps referenced by the filter)
    for model_class in app_data_models_to_join:
        if not _is_table_already_joined(query_base, model_class):
            query_base = query_base.outerjoin(
                model_class, and_(Host.org_id == model_class.org_id, Host.id == model_class.host_id)
            )

    return filter_expressions, query_base
