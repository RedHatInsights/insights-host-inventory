from __future__ import annotations

from collections.abc import Callable
from enum import Enum
from typing import Any

from flask import current_app
from flask_sqlalchemy.query import Query
from sqlalchemy import and_
from sqlalchemy import func
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy.sql.elements import BinaryExpression
from sqlalchemy.sql.elements import BooleanClauseList

from api.filtering.db_filters import find_stale_host_in_window
from api.filtering.db_filters import stale_timestamp_filter
from api.filtering.db_filters import staleness_to_conditions
from api.filtering.db_filters import update_query_for_owner_id
from api.staleness_query import get_staleness_obj
from app.auth.identity import Identity
from app.config import COMPOUND_ID_FACTS
from app.config import COMPOUND_ID_FACTS_MAP
from app.config import ID_FACTS
from app.config import ID_FACTS_USE_SUBMAN_ID
from app.config import IMMUTABLE_ID_FACTS
from app.exceptions import InventoryException
from app.logging import get_logger
from app.models import Group
from app.models import Host
from app.models import HostGroupAssoc
from app.models import HostStaticSystemProfile
from app.models import LimitedHost
from app.models import db
from app.serialization import build_system_profile_from_normalized
from app.serialization import serialize_canonical_facts
from app.serialization import serialize_staleness_to_dict
from app.staleness_serialization import get_sys_default_staleness
from app.staleness_states import HostStalenessStatesDbFilters
from lib import metrics
from lib.feature_flags import FLAG_HBI_DEDUP_IGNORE_INSIGHTS_ID
from lib.feature_flags import get_flag_value

__all__ = (
    "AddHostResult",
    "extract_immutable_and_id_facts",
    "add_host",
    "multiple_canonical_facts_host_query",
    "create_new_host",
    "find_existing_host",
    "find_non_culled_hosts",
    "update_existing_host",
    "host_query",
)

AddHostResult = Enum("AddHostResult", ("created", "updated"))

logger = get_logger(__name__)


def add_host(
    input_host: Host,
    identity: Identity,
    update_system_profile: bool = True,
    operation_args: dict | None = None,
    existing_hosts: list[Host] | None = None,
    *,
    before_update: Callable[[], None] | None = None,
) -> tuple[Host, AddHostResult]:
    """
    Add or update a host

    Required parameters:
    - at least one of the canonical facts fields is required
    - org_id

     The only supported argument in the operation_args for now is "defer_to_reporter".
     It is documented here:
     https://inscope.corp.redhat.com/docs/default/Component/consoledot-pages/services/inventory/#expected-message-format
    """
    # Import here to avoid circular import
    from lib.group_repository import get_or_create_ungrouped_hosts_group_for_identity
    from lib.group_repository import serialize_group

    if operation_args is None:
        operation_args = {}

    matched_host = None
    canonical_facts = serialize_canonical_facts(input_host, include_none=False)
    dedup_ignore_insights_id = get_flag_value(FLAG_HBI_DEDUP_IGNORE_INSIGHTS_ID, identity.org_id)
    if existing_hosts:
        # First, try to match the host in memory - from the provided list of existing hosts
        matched_host = find_existing_host(
            identity,
            canonical_facts,
            existing_hosts,
            nomatch_insights_id=dedup_ignore_insights_id,
        )
    if matched_host is None:
        # If the list of existing hosts was not provided, or the match was not found, try querying DB
        matched_host = find_existing_host(
            identity,
            canonical_facts,
            nomatch_insights_id=dedup_ignore_insights_id,
        )

    group = get_or_create_ungrouped_hosts_group_for_identity(identity)
    input_host.groups = [
        serialize_group(group, identity.org_id, getattr(identity, "account_number", None), with_host_count=False)
    ]

    if matched_host:
        if before_update is not None:
            before_update()
        defer_to_reporter = operation_args.get("defer_to_reporter")
        if defer_to_reporter is not None:
            logger.debug("host_repository.add_host: defer_to_reporter = %s", defer_to_reporter)
            if not matched_host.reporter_stale(defer_to_reporter):
                logger.debug("host_repository.add_host: setting update_system_profile = False")
                update_system_profile = False

        return update_existing_host(matched_host, input_host, update_system_profile)
    else:
        # create a new host group association for the host
        assoc = HostGroupAssoc(input_host.id, group.id, identity.org_id)
        db.session.add(assoc)

        return create_new_host(input_host)


def extract_immutable_and_id_facts(canonical_facts: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Returns two dictionaries:
    - immutable_facts: All immutable facts present in the canonical facts, together with their compound facts
    - id_facts: All id facts present in the canonical facts, except for the immutable facts
    """
    id_fields = ID_FACTS_USE_SUBMAN_ID if current_app.config["USE_SUBMAN_ID"] else ID_FACTS
    logger.debug(f"Using {id_fields} for deduplication")

    immutable_facts = {}
    id_facts = {}

    # Iterate through the ID fields in the priority order
    for key in id_fields:
        if key not in canonical_facts.keys():
            continue

        if key in IMMUTABLE_ID_FACTS:
            immutable_facts[key] = canonical_facts[key]
            # Add compound facts (for example, add provider_type if provider_id is present)
            if compound_fact := COMPOUND_ID_FACTS_MAP.get(key):  # noqa: SIM102
                if compound_fact_value := canonical_facts.get(compound_fact):
                    immutable_facts[compound_fact] = compound_fact_value
        else:
            id_facts[key] = canonical_facts[key]

    return immutable_facts, id_facts


@metrics.host_dedup_processing_time.time()
def find_existing_host(
    identity: Identity,
    canonical_facts: dict[str, Any],
    from_hosts: list[Host] | None = None,
    nomatch_insights_id: bool = False,
) -> Host | None:
    logger.debug(f"find_existing_host({identity}, {canonical_facts}, {from_hosts})")
    immutable_facts, id_facts = extract_immutable_and_id_facts(canonical_facts)

    # First search based on immutable id facts.
    if immutable_facts:  # noqa: SIM102
        if existing_host := _find_host_by_multiple_facts_in_db_or_in_memory(identity, immutable_facts, from_hosts):
            return existing_host

    if not id_facts:
        return None

    # Now search based on other ID facts
    # Dicts have been ordered since Python 3.7, so the priority ordering will be respected
    for target_key, target_value in id_facts.items():
        # Keep immutable facts in the search to prevent matching if they are different.
        target_facts = dict(immutable_facts, **{target_key: target_value})

        # Ensure both components of compound facts are collected.
        if compound_fact := COMPOUND_ID_FACTS_MAP.get(target_key):  # noqa: SIM102
            if compound_fact_value := canonical_facts.get(compound_fact):
                target_facts[compound_fact] = compound_fact_value

        # A stored subscription manager ID may be missing, but it must not disagree.
        # This still matches a host known only by insights ID, and rejects a clone
        # whose subscription manager ID is different.
        if nomatch_insights_id and target_key == "insights_id" and "subscription_manager_id" in canonical_facts:
            target_facts["subscription_manager_id"] = canonical_facts["subscription_manager_id"]

        if existing_host := _find_host_by_multiple_facts_in_db_or_in_memory(identity, target_facts, from_hosts):
            return existing_host

    return None


def find_existing_host_by_id(identity: Identity, host_id: str) -> Host | None:
    query = host_query(identity.org_id).filter(Host.id == host_id)
    query = update_query_for_owner_id(identity, query)
    return find_non_culled_hosts(query, identity.org_id).order_by(Host.modified_on.desc()).first()


def find_existing_hosts_by_id_list(identity: Identity, host_id_list: list[str]) -> list[Host]:
    query = host_query(identity.org_id).filter(Host.id.in_(host_id_list))
    query = update_query_for_owner_id(identity, query)
    return find_non_culled_hosts(query, identity.org_id).all()


def _find_host_by_multiple_facts_in_db_or_in_memory(
    identity: Identity, canonical_facts: dict[str, str], from_hosts: list[Host] | None = None
) -> Host | None:
    if from_hosts:
        with metrics.find_host_by_facts_in_memory.time():
            existing_hosts = list(
                filter(multiple_canonical_facts_host_query_in_memory(identity, canonical_facts), from_hosts)
            )
        return existing_hosts[0] if existing_hosts else None

    with metrics.find_host_by_facts_in_db.time():
        return (
            multiple_canonical_facts_host_query(identity, canonical_facts, restrict_to_owner_id=False)
            .order_by(Host.modified_on.desc())
            .first()
        )


# The CanonicalFactsSchema ensures that both components of compound
# canonical facts are provided. This check is included to detect any
# unforeseen issues.
def _check_compound_id_facts(canonical_facts: dict[str, Any]) -> None:
    for key, value in COMPOUND_ID_FACTS_MAP.items():
        if key in canonical_facts and value not in canonical_facts:
            raise InventoryException(title="Invalid request", detail=f"Unpaired compound fact: {key} missing {value}")


def multiple_canonical_facts_host_query(
    identity: Identity, canonical_facts: dict[str, Any], restrict_to_owner_id: bool = True
) -> Query:
    _check_compound_id_facts(canonical_facts)

    base_query = host_query(identity.org_id)
    query = base_query.filter(
        contains_no_incorrect_facts_filter(canonical_facts),
        matches_at_least_one_canonical_fact_filter(canonical_facts),
    )
    if restrict_to_owner_id:
        query = update_query_for_owner_id(identity, query)
    return find_non_culled_hosts(query, identity.org_id)


def multiple_canonical_facts_host_query_in_memory(
    identity: Identity, canonical_facts: dict[str, Any]
) -> Callable[[Host], bool]:
    def _query(host: Host) -> bool:
        return (
            host.org_id == identity.org_id
            and contains_no_incorrect_facts_filter_in_memory(host, canonical_facts)
            and matches_at_least_one_canonical_fact_filter_in_memory(host, canonical_facts)
        )

    return _query


def find_hosts_by_staleness_job(staleness_types, org_id):
    logger.debug("find_hosts_by_staleness(%s)", staleness_types)
    staleness_obj = serialize_staleness_to_dict(get_staleness_obj(org_id))
    staleness_conditions = staleness_to_conditions(staleness_obj, staleness_types, stale_timestamp_filter)

    return or_(False, *staleness_conditions)


def find_stale_hosts(org_id, last_run_secs, job_start_time):
    logger.debug("finding stale hosts with custom staleness")
    staleness_obj = serialize_staleness_to_dict(get_staleness_obj(org_id))
    staleness_conditions = find_stale_host_in_window(staleness_obj, last_run_secs, job_start_time)

    return or_(False, *staleness_conditions)


def find_stale_host_sys_default_staleness(last_run_secs, job_start_time):
    logger.debug("finding stale hosts with system default staleness")
    sys_default_staleness = serialize_staleness_to_dict(get_sys_default_staleness())
    staleness_conditions = find_stale_host_in_window(sys_default_staleness, last_run_secs, job_start_time)

    return or_(False, *staleness_conditions)


def find_hosts_sys_default_staleness(staleness_types):
    logger.debug("find hosts with system default staleness")
    sys_default_staleness = serialize_staleness_to_dict(get_sys_default_staleness())
    staleness_conditions = staleness_to_conditions(sys_default_staleness, staleness_types, stale_timestamp_filter)

    return or_(False, *staleness_conditions)


def _excluded_hosts_filter(org_id: str):
    """Filter matching hosts that should be excluded from active counts.

    Matches hosts that are culled: ``now >= last_check_in +
    conventional_time_to_delete`` for the org's staleness settings.
    """
    staleness_obj = serialize_staleness_to_dict(get_staleness_obj(org_id))
    staleness_filter = HostStalenessStatesDbFilters(staleness_obj)
    return staleness_filter.culled()


def find_non_culled_hosts(query: Query, org_id: str) -> Query:
    return query.filter(not_(_excluded_hosts_filter(org_id)))


@metrics.new_host_commit_processing_time.time()
def create_new_host(input_host: Host) -> tuple[Host, AddHostResult]:
    logger.debug("Creating a new host")

    input_host.save()

    metrics.create_host_count.inc()
    logger.debug("Created host (uncommitted):%s", input_host)

    return input_host, AddHostResult.created


@metrics.update_host_commit_processing_time.time()
def update_existing_host(
    existing_host: Host, input_host: Host, update_system_profile: bool
) -> tuple[Host, AddHostResult]:
    logger.debug("Updating an existing host")
    logger.debug(f"existing host = {existing_host}")

    existing_host.update(input_host, update_system_profile)

    metrics.update_host_count.inc()
    logger.debug("Updated host (uncommitted):%s", existing_host)

    return existing_host, AddHostResult.updated


def contains_no_incorrect_facts_filter(canonical_facts: dict[str, Any]) -> BinaryExpression:
    # Does not contain any incorrect CF values
    # Incorrect value = AND( column has value, column value != expected value )
    # -> NOT( OR( *Incorrect values ) )
    filter_: tuple = ()
    for key, value in canonical_facts.items():
        column = getattr(Host, key, None)
        if column is not None:
            # Check if column has a value AND it doesn't match the expected value
            filter_ += (and_(column.isnot(None), column != value),)

    return not_(or_(*filter_))


def contains_no_incorrect_facts_filter_in_memory(host: Host, canonical_facts: dict[str, Any]) -> bool:
    def _per_fact_query(host: Host, key: str, value: Any) -> bool:
        # Either the column has no value, or the value matches
        host_value = getattr(host, key, None)
        return host_value is None or host_value == value

    return all(_per_fact_query(host, key, value) for key, value in canonical_facts.items())


def matches_at_least_one_canonical_fact_filter(canonical_facts: dict[str, Any]) -> BooleanClauseList:
    # Contains at least one correct CF value
    # Correct value = column value == expected value
    # -> OR( *correct values )
    filter_: tuple = ()
    for key, value in canonical_facts.items():
        # Don't include the second component of compound canonical facts
        # in the OR logic of the query. It was already included in the
        # AND logic generated by contains_no_incorrect_facts_filter().
        if key in COMPOUND_ID_FACTS:
            continue
        column = getattr(Host, key, None)
        if column is not None:
            filter_ += (column == value,)

    return or_(*filter_)


def matches_at_least_one_canonical_fact_filter_in_memory(host: Host, canonical_facts: dict[str, Any]) -> bool:
    return any(getattr(host, key, None) == value for key, value in canonical_facts.items())


def update_system_profile(input_host: Host | LimitedHost, identity: Identity):
    system_profile_data = build_system_profile_from_normalized(input_host)

    if not system_profile_data:
        raise InventoryException(
            title="Invalid request", detail="Cannot update System Profile, since no System Profile data was provided."
        )

    if input_host.id:
        existing_host = find_existing_host_by_id(identity, input_host.id)
    else:
        input_host_canonical_facts = serialize_canonical_facts(input_host, include_none=False)
        existing_host = find_existing_host(
            identity,
            input_host_canonical_facts,
            nomatch_insights_id=get_flag_value(FLAG_HBI_DEDUP_IGNORE_INSIGHTS_ID, identity.org_id),
        )

    if existing_host:
        logger.debug("Updating system profile on an existing host")
        logger.debug(f"existing host = {existing_host}")

        existing_host.update_system_profile(system_profile_data)

        metrics.update_host_count.inc()
        logger.debug("Updated system profile for host (uncommitted):%s", existing_host)

        return existing_host, AddHostResult.updated
    else:
        raise InventoryException(
            title="Invalid request", detail="Could not find an existing host with the provided facts."
        )


def get_host_list_by_id_list_from_db(host_id_list, identity, rbac_filter=None, columns=None) -> Query:
    filters = [
        Host.org_id == identity.org_id,
        Host.id.in_(host_id_list),
    ]
    if rbac_filter and "groups" in rbac_filter:
        rbac_group_filters = [HostGroupAssoc.group_id.in_(rbac_filter["groups"])]
        if None in rbac_filter["groups"]:
            rbac_group_filters.extend(
                [
                    HostGroupAssoc.group_id.is_(None),
                    Group.ungrouped.is_(True),
                ]
            )

        filters += (or_(*rbac_group_filters),)

    query = Host.query.outerjoin(HostGroupAssoc).outerjoin(Group).filter(*filters).group_by(Host.id, Host.org_id)
    if columns:
        query = query.with_entities(*columns)
    return find_non_culled_hosts(update_query_for_owner_id(identity, query), identity.org_id)


def get_host_counts_batch(org_id: str, group_ids: list[str]) -> dict[str, int]:
    """
    Get host counts for multiple groups in a single efficient batch query.

    Uses a "total minus culled" strategy: counts all members from hosts_groups
    (cheap index-only scan, no join to the wide hosts table) and subtracts the
    small number of culled hosts. Only culled hosts trigger a
    join to the hosts table.

    Args:
        org_id: Organization ID
        group_ids: List of group UUIDs to get host counts for

    Returns:
        Dictionary mapping group_id -> host_count
        Groups with no hosts will have count of 0

    Example:
        counts = get_host_counts_batch('org123', ['uuid1', 'uuid2', 'uuid3'])
        # Returns: {'uuid1': 150, 'uuid2': 0, 'uuid3': 45}
    """
    if not group_ids:
        return {}

    # Count ALL members per group from hosts_groups only (index-only scan, no join).
    total_query = (
        db.session.query(HostGroupAssoc.group_id, func.count().label("total"))
        .filter(HostGroupAssoc.org_id == org_id, HostGroupAssoc.group_id.in_(group_ids))
        .group_by(HostGroupAssoc.group_id)
    )
    total_map = {str(gid): total for gid, total in total_query.all()}

    # Count EXCLUDED members: culled (last_check_in + delete window).
    # This query joins the hosts table but matches very few rows (typically <1%).
    excluded_query = (
        db.session.query(HostGroupAssoc.group_id, func.count().label("excluded"))
        .join(Host, and_(HostGroupAssoc.host_id == Host.id, HostGroupAssoc.org_id == Host.org_id))
        .filter(
            HostGroupAssoc.org_id == org_id,
            HostGroupAssoc.group_id.in_(group_ids),
            _excluded_hosts_filter(org_id),
        )
        .group_by(HostGroupAssoc.group_id)
    )
    excluded_map = {str(gid): excluded for gid, excluded in excluded_query.all()}

    return {str(gid): max(total_map.get(str(gid), 0) - excluded_map.get(str(gid), 0), 0) for gid in group_ids}


def get_group_ids_ordered_by_host_count(
    org_id: str,
    per_page: int,
    page: int,
    order_how: str | None = None,
) -> tuple[list[str], int]:
    """
    Get group IDs ordered by host count with pagination (for RBAC v2 workspaces).

    This is optimized for the scenario where you want to order groups by host_count
    without any filters. The database does the ordering and pagination efficiently.

    NOTE: This function includes groups with 0 hosts (empty groups) to maintain
    parity with RBAC v1 behavior.

    Args:
        org_id: Organization ID
        per_page: Number of results per page
        page: Page number (1-based)
        order_how: Sort direction ('ASC' or 'DESC'), defaults to 'DESC'

    Returns:
        Tuple of:
        - List of group_ids for the requested page, ordered by host_count
        - Total count of all groups in the organization (including empty groups)

    Example:
        group_ids, total = get_group_ids_ordered_by_host_count('org123', 100, 1, 'DESC')
        # group_ids: ['uuid5', 'uuid2', ...] (100 IDs with highest counts, including empty groups)
        # total: 5000 (all groups, including empty ones)
    """
    from sqlalchemy import desc
    from sqlalchemy import func

    # Get total count of ALL groups (including those with 0 hosts)
    # Query from Group table, not HostGroupAssoc, to include empty groups
    total = db.session.query(func.count(Group.id)).filter(Group.org_id == org_id).scalar() or 0

    # Query to get group_ids ordered by host count
    # Start from Group table with LEFT OUTER JOINs to include groups with 0 hosts
    # Build staleness filter that includes NULL hosts (groups with no hosts)
    staleness_obj = serialize_staleness_to_dict(get_staleness_obj(org_id))
    host_staleness_states_filters = HostStalenessStatesDbFilters(staleness_obj)

    query = (
        db.session.query(Group.id.label("group_id"), func.count(Host.id).label("host_count"))
        .outerjoin(HostGroupAssoc)
        .outerjoin(Host)
        .filter(Group.org_id == org_id)
        # Include groups with no hosts (Host.id IS NULL) OR groups with non-culled hosts
        # This ensures empty groups still appear in results with host_count = 0
        .filter(or_(Host.id.is_(None), not_(host_staleness_states_filters.culled())))
        .group_by(Group.id)
    )

    # Order by host count (default DESC for host_count ordering)
    # Groups with 0 hosts will have host_count = 0
    query = query.order_by("host_count") if order_how == "ASC" else query.order_by(desc("host_count"))

    # Apply pagination
    offset = (page - 1) * per_page
    query = query.limit(per_page).offset(offset)

    # Execute query
    results = query.all()

    # Extract just the group_ids
    group_ids = [str(gid) for gid, count in results]

    return group_ids, total


# Ensures that the query is filtered by org_id
def host_query(
    org_id: str,
) -> Query:
    return Host.query.filter(Host.org_id == org_id)


def host_exists(host_id, org_id, session=None):
    """Return True when a specific host row still exists in the database."""
    session = session or db.session
    return session.query(Host.id).filter(Host.id == host_id, Host.org_id == org_id).first() is not None


def insights_id_owner_has_multiple_hosts(org_id: str, insights_id: str, owner_id: str) -> bool:
    """True when more than one visible host shares this insights ID and owner.

    The system-client cache stores a single host for that pair. A second host
    must not replace that entry, or GET /hosts returns only the cached one.
    """
    query = (
        db.session.query(Host.id)
        .join(Host.static_system_profile)
        .filter(
            Host.org_id == org_id,
            Host.insights_id == insights_id,
            HostStaticSystemProfile.org_id == org_id,
            HostStaticSystemProfile.owner_id == owner_id,
        )
    )
    return len(find_non_culled_hosts(query, org_id).limit(2).all()) > 1
