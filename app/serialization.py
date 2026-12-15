from __future__ import annotations

from datetime import UTC
from typing import Any
from uuid import UUID

from dateutil.parser import isoparse
from marshmallow import ValidationError
from sqlalchemy.orm.exc import DetachedInstanceError

from api.staleness_query import get_staleness_obj
from app.auth import get_current_identity
from app.config import CANONICAL_FACTS_FIELDS
from app.config import DEFAULT_INSIGHTS_ID
from app.culling import Conditions
from app.exceptions import InputFormatException
from app.exceptions import ValidationException
from app.logging import get_logger
from app.models import CanonicalFactsSchema
from app.models import Group
from app.models import Host
from app.models import HostSchema
from app.models import LimitedHost
from app.models import LimitedHostSchema
from app.models.constants import WORKLOADS_FIELDS
from app.models.system_profile_transformer import DYNAMIC_FIELDS
from app.models.system_profile_transformer import STATIC_FIELDS
from app.models.views import InventoryView
from app.staleness_serialization import AttrDict
from app.staleness_serialization import _get_staleness_timestamps
from app.utils import Tag

logger = get_logger(__name__)

__all__ = (
    "deserialize_host",
    "serialize_host",
    "serialize_host_system_profile",
    "serialize_canonical_facts",
)


_EXPORT_SERVICE_FIELDS = [
    "display_name",
    "fqdn",
    "host_id",
    "subscription_manager_id",
    "satellite_id",
    "group_id",
    "group_name",
    "os_release",
    "updated",
    "state",
    "tags",
    "host_type",
    "bios_uuid",
    "satellite_managed",
    "cloud_provider",
    "is_marketplace",
    "ip_addresses",
]

CORE_VIEW_FIELDS_TO_EXPORT_FIELDS: dict[str, list[str]] = {
    "display_name": ["display_name"],
    "group_name": ["group_name"],
    "operating_system": ["os_release"],
    "last_check_in": ["last_check_in"],
    "updated": ["updated"],
    "created": ["created"],
    "status": ["state"],
    "tags": ["tags"],
    "infrastructure": ["infrastructure_type"],
    "vendor": ["infrastructure_vendor"],
    "workload": ["workloads"],
    "per_reporter_staleness": ["data_collector"],
}

ALWAYS_INCLUDED_EXPORT_FIELDS = ["host_id"]

TAG_COLUMN_PREFIX = "tag:"
# Multi-value tags are shown as a single comma-separated cell, in CSV and JSON alike.
TAG_VALUE_SEPARATOR = ", "

DEFAULT_FIELDS = (
    "id",
    "account",
    "org_id",
    "display_name",
    "ansible_host",
    "facts",
    "reporter",
    "per_reporter_staleness",
    "stale_timestamp",
    "stale_warning_timestamp",
    "culled_timestamp",
    "created",
    "updated",
    "groups",
    "workspace",
    "last_check_in",
    "openshift_cluster_id",
)

ADDITIONAL_HOST_MQ_FIELDS = (
    "tags",
    "system_profile",
)


def deserialize_host(
    raw_data: dict, schema: type[HostSchema | LimitedHostSchema] = HostSchema, system_profile_spec: dict | None = None
) -> Host | LimitedHost:
    try:
        validated_data = schema(system_profile_schema=system_profile_spec).load(raw_data)
    except ValidationError as e:
        # Get the field name and data for each invalid field
        invalid_data = {k: e.data.get(k, "<missing>") for k in e.messages.keys()}
        raise ValidationException(str(e.messages) + "; Invalid data: " + str(invalid_data)) from None

    canonical_facts = normalize_canonical_facts(validated_data)
    facts = _deserialize_facts(validated_data.get("facts"))
    tags = _deserialize_tags(validated_data.get("tags"))
    tags_alt = validated_data.get("tags_alt", [])
    main_data = {**validated_data, **canonical_facts}
    return schema.build_model(main_data, facts, tags, tags_alt)


def deserialize_canonical_facts(raw_data, all=False):
    if all:
        return _deserialize_all_canonical_facts(raw_data)

    try:
        validated_data = CanonicalFactsSchema().load(raw_data, partial=all)
    except ValidationError as e:
        raise ValidationException(str(e.messages)) from None

    return normalize_canonical_facts(validated_data)


# Removes any null canonical facts from a serialized host.
def remove_null_canonical_facts(serialized_host: dict):
    for field_name in CANONICAL_FACTS_FIELDS:
        if field_name in serialized_host and serialized_host[field_name] is None:
            del serialized_host[field_name]


_STATIC_FIELD_SET = set(STATIC_FIELDS)
_DYNAMIC_FIELD_SET = set(DYNAMIC_FIELDS) | WORKLOADS_FIELDS


def _determine_profile_sources(requested_fields: set[str] | None) -> tuple[str, ...]:
    """Determine which profile relationships to access based on requested fields.

    Avoids triggering lazy loads on relationships whose data isn't needed.
    """
    if not requested_fields:
        return ("static_system_profile", "dynamic_system_profile")

    sources: tuple[str, ...] = ()
    if requested_fields & _STATIC_FIELD_SET:
        sources += ("static_system_profile",)
    if requested_fields & _DYNAMIC_FIELD_SET:
        sources += ("dynamic_system_profile",)

    return sources or ("static_system_profile", "dynamic_system_profile")


def build_system_profile_from_normalized(host: Host, system_profile_fields: list[str] | None = None) -> dict:
    """
    Build system profile dict from static and dynamic tables.
    Used for serialization since system_profile_facts column was removed.
    """
    system_profile = {}

    EXCLUDE_FIELDS = {"org_id", "host_id"}

    requested_fields = set(system_profile_fields) if system_profile_fields else None

    sources_to_check = _determine_profile_sources(requested_fields)

    for attr_name in sources_to_check:
        try:
            profile_source = getattr(host, attr_name, None)
            if not profile_source:
                continue

            for column in profile_source.__table__.columns:
                field_name = column.name

                if field_name in EXCLUDE_FIELDS:
                    continue

                if requested_fields and field_name not in requested_fields:
                    continue

                value = getattr(profile_source, field_name, None)

                if value is not None:
                    serializer = SP_FIELD_SERIALIZERS.get(field_name)
                    system_profile[field_name] = serializer(value) if serializer else value

        except DetachedInstanceError:
            pass

    return system_profile


def serialize_host(
    host: Host | LimitedHost,
    staleness: AttrDict,
    for_mq: bool = True,
    additional_fields: tuple = tuple(),
    system_profile_fields: list[str] | None = None,
):
    """
    Serialize a host for API and MQ consumers.

    Args:
        host: Host object to serialize.
        for_mq: Whether to serialize for MQ consumers.
        additional_fields: Additional fields to serialize.
        staleness: Staleness configuration to use for staleness calculations.
        system_profile_fields: System profile fields to serialize.
    """

    # Compute staleness timestamps for this host
    st_timestamps = _get_staleness_timestamps(host, staleness)

    fields = DEFAULT_FIELDS + additional_fields

    if for_mq:
        fields += ADDITIONAL_HOST_MQ_FIELDS

    # Base serialization
    serialized_host = {**serialize_canonical_facts(host)}

    # Define field mapping to avoid repeated "if" conditions
    field_mapping = {
        "id": lambda: serialize_uuid(host.id),
        "account": lambda: host.account,
        "org_id": lambda: host.org_id,
        "display_name": lambda: host.display_name,
        "ansible_host": lambda: host.ansible_host,
        "facts": lambda: serialize_facts(host.facts),
        "reporter": lambda: host.reporter,
        "per_reporter_staleness": lambda: _serialize_per_reporter_staleness(host, staleness),
        "stale_timestamp": lambda: _serialize_staleness_to_string(st_timestamps["stale_timestamp"]),
        "stale_warning_timestamp": lambda: _serialize_staleness_to_string(st_timestamps["stale_warning_timestamp"]),
        "culled_timestamp": lambda: _serialize_staleness_to_string(st_timestamps["deletion_timestamp"]),
        "created": lambda: _serialize_datetime(host.created_on),
        "updated": lambda: _serialize_datetime(host.modified_on),
        "last_check_in": lambda: _serialize_datetime(host.last_check_in),
        "tags": lambda: _serialize_tags(host.tags),
        "tags_alt": lambda: host.tags_alt,
        "state": lambda: Conditions.find_host_state(
            stale_timestamp=st_timestamps["stale_timestamp"],
            stale_warning_timestamp=st_timestamps["stale_warning_timestamp"],
        ),
        "host_type": lambda: host.host_type,
        "os_release": lambda: host.static_system_profile.os_release if host.static_system_profile else None,
        "openshift_cluster_id": lambda: serialize_uuid(host.openshift_cluster_id),
    }

    # Process each field dynamically
    serialized_host |= {key: func() for key, func in field_mapping.items() if key in fields}

    # Handle system_profile separately due to its complexity
    if "system_profile" in fields:
        serialized_host["system_profile"] = build_system_profile_from_normalized(host, system_profile_fields)

        if serialized_host["system_profile"]:
            serialized_host["system_profile"] = _sanitize_workloads_none_values(serialized_host["system_profile"])

        # Map host_type for backward compatibility with downstream apps (cyndi)
        # Downstream apps only recognize "edge" vs empty values
        if for_mq and serialized_host["system_profile"].get("host_type"):
            serialized_host["system_profile"]["host_type"] = _map_host_type_for_backward_compatibility(
                serialized_host["system_profile"]["host_type"]
            )

        # Re-filter to only keep requested fields
        if system_profile_fields:
            serialized_host["system_profile"] = {
                k: v for k, v in serialized_host["system_profile"].items() if k in system_profile_fields
            }

    # Handle groups separately
    if "groups" in fields:
        serialized_host["groups"] = (
            [
                {"name": group["name"], "id": group["id"], "ungrouped": group.get("ungrouped", False)}
                for group in host.groups
            ]
            if for_mq and host.groups
            else host.groups or []
        )

    # Workspace is the single object from groups (hosts belong to at most one workspace).
    # Prefer the already-serialized groups list; fall back to the raw JSONB column (also dicts).
    if "workspace" in fields:
        groups = serialized_host.get("groups") if "groups" in serialized_host else (host.groups or [])
        serialized_host["workspace"] = groups[0] if groups else None

    return serialized_host


# Matches insights-inventory-frontend
DATA_COLLECTOR_LABELS = {
    "puptoo": "insights-client",
    "rhsm-conduit": "subscription-manager",
    "rhsm-system-profile-bridge": "subscription-manager",
    "satellite": "Satellite",
    "discovery": "Discovery",
}


def _root_keys(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, dict):
        return [str(key) for key in value.keys()]
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value]
    if isinstance(value, str):
        return [value]
    return []


def _extract_root_keys(value: Any) -> str | None:
    keys = _root_keys(value)
    return ", ".join(keys) if keys else None


def _format_data_collectors(value: Any) -> str | None:
    labels: list[str] = []
    seen: set[str] = set()
    for reporter in _root_keys(value):
        label = DATA_COLLECTOR_LABELS.get(reporter, reporter)
        if label not in seen:
            seen.add(label)
            labels.append(label)
    return ", ".join(labels) if labels else None


def parse_tag_column_key(column_key: str) -> tuple[str | None, str]:
    """Split ``tag:<namespace>/<key>`` (or ``tag:<key>``) at the first slash into (namespace, key).

    Mirrors the frontend's ``parseTagColumnKey``. Only used to label a column: the
    split is ambiguous for an un-namespaced key containing ``/``, so never use it
    to look up values (see ``_group_tag_values_by_identity``).
    """
    namespace: str | None
    namespace, separator, key = column_key.removeprefix(TAG_COLUMN_PREFIX).partition("/")
    if not separator:
        return None, namespace or ""
    return namespace, key


def _group_tag_values_by_identity(nested_tags) -> dict[str, list[str]]:
    """Group a host's tag values by tag identity: ``<namespace>/<key>``, or the bare key without a namespace.

    This is the frontend's ``groupTagsByIdentity`` rule, which is what a saved
    ``tag:<identity>`` column refers to. Identities are matched as whole strings,
    so an un-namespaced key containing ``/`` is found under the same identity the
    table uses. Values are de-duplicated and None values are skipped.
    """
    grouped: dict[str, list[str]] = {}
    for stored_namespace, keys in (nested_tags or {}).items():
        namespace = Tag.serialize_namespace(stored_namespace)
        for key, tag_values in (keys or {}).items():
            if isinstance(tag_values, str):
                tag_values = [tag_values]
            values = grouped.setdefault(f"{namespace}/{key}" if namespace else key, [])
            for value in tag_values or []:
                if value is not None and value not in values:
                    values.append(value)
    return grouped


def _serialize_tag_column(tag_values_by_identity: dict[str, list[str]], column_key: str) -> str | None:
    """Value(s) of the tag a ``tag:<identity>`` column refers to, joined into one cell.

    None when the host lacks the tag or the tag has no value.
    """
    values = tag_values_by_identity.get(column_key.removeprefix(TAG_COLUMN_PREFIX))
    return TAG_VALUE_SEPARATOR.join(values) if values else None


def serialize_host_row_for_export(row, *, staleness, fields: list[str] | None = None):
    """Serialize a flat query row (no ORM relationship access) for the export service."""
    groups = getattr(row, "groups", None)
    group_id = groups[0]["id"] if groups else None
    group_name = groups[0]["name"] if groups else None

    last_check_in = getattr(row, "last_check_in", None)
    if last_check_in:
        st_timestamps = _get_staleness_timestamps(row, staleness, last_check_in=last_check_in)
        state = Conditions.find_host_state(
            stale_timestamp=st_timestamps["stale_timestamp"],
            stale_warning_timestamp=st_timestamps["stale_warning_timestamp"],
        )
    else:
        state = None

    modified_on = getattr(row, "modified_on", None)
    created_on = getattr(row, "created_on", None)
    reporters = getattr(row, "reporters", None)

    export_fields = fields if fields is not None else _EXPORT_SERVICE_FIELDS

    field_values = {
        "display_name": getattr(row, "display_name", None),
        "fqdn": getattr(row, "fqdn", None),
        "host_id": serialize_uuid(getattr(row, "id", None)),
        "subscription_manager_id": getattr(row, "subscription_manager_id", None),
        "satellite_id": getattr(row, "satellite_id", None),
        "group_id": group_id,
        "group_name": group_name,
        "os_release": getattr(row, "os_release", None),
        "updated": _serialize_datetime(modified_on) if modified_on else None,
        "created": _serialize_datetime(created_on) if created_on else None,
        "last_check_in": _serialize_datetime(last_check_in) if last_check_in else None,
        "data_collector": _format_data_collectors(getattr(row, "per_reporter_staleness", None) or reporters),
        "state": state,
        "tags": _serialize_tags(getattr(row, "tags", None)),
        "host_type": getattr(row, "host_type", None) or "conventional",
        "bios_uuid": getattr(row, "bios_uuid", None),
        "satellite_managed": getattr(row, "satellite_managed", None),
        "cloud_provider": getattr(row, "cloud_provider", None),
        "is_marketplace": getattr(row, "is_marketplace", None),
        "ip_addresses": getattr(row, "ip_addresses", None),
        "operating_system": getattr(row, "operating_system", None),
        "infrastructure_type": getattr(row, "infrastructure_type", None),
        "infrastructure_vendor": getattr(row, "infrastructure_vendor", None),
        "workloads": _extract_root_keys(getattr(row, "workloads", None)),
    }

    tag_fields = [field for field in export_fields if field.startswith(TAG_COLUMN_PREFIX)]
    if tag_fields:
        tag_values_by_identity = _group_tag_values_by_identity(getattr(row, "tags", None))
        for field in tag_fields:
            field_values[field] = _serialize_tag_column(tag_values_by_identity, field)

    return {field: field_values.get(field) for field in export_fields if field in field_values}


def serialize_group_without_host_count(group: Group) -> dict:
    return {
        "id": serialize_uuid(group.id),
        "org_id": group.org_id,
        "account": group.account,
        "name": group.name,
        "ungrouped": bool(group.ungrouped),
        "created": _serialize_datetime(group.created_on),
        "updated": _serialize_datetime(group.modified_on),
    }


def serialize_group_with_host_count(group: Group, host_count: int) -> dict:
    return {**serialize_group_without_host_count(group), "host_count": host_count}


def serialize_db_group_with_host_count(group: Group, host_count: int) -> dict:
    """
    Serialize a database Group object with host count.

    Args:
        group: A Group ORM object from the database
        host_count: The number of hosts in the group

    Returns:
        Dictionary containing serialized group data with host_count
    """
    return {
        "id": serialize_uuid(group.id),
        "org_id": group.org_id,
        "account": group.account,
        "name": group.name,
        "ungrouped": bool(group.ungrouped),
        "created": _serialize_datetime(group.created_on),
        "updated": _serialize_datetime(group.modified_on),
        "host_count": host_count,
    }


def serialize_rbac_workspace_with_host_count(
    workspace: dict, org_id: str, account: str | None, host_count: int
) -> dict:
    """
    Serialize an RBAC v2 workspace dictionary with host count.

    Args:
        workspace: A dictionary from RBAC v2 with workspace data
        org_id: The Organization ID of the workspace
        account: The account_number from user identity (RBAC v2 doesn't provide this)
        host_count: The number of hosts in the workspace

    Returns:
        Dictionary containing serialized workspace data with host_count
    """
    # Parse and re-serialize datetime fields to ensure consistent format with DB groups
    # RBAC v2 returns ISO strings, we normalize them to match DB serialization format
    created_dt = _deserialize_datetime(workspace.get("created")) if workspace.get("created") else None
    updated_dt = _deserialize_datetime(workspace.get("modified")) if workspace.get("modified") else None

    return {
        "id": serialize_uuid(workspace["id"]),
        "org_id": org_id,
        "account": account or None,
        "name": workspace.get("name"),
        "ungrouped": workspace.get("type") == "ungrouped-hosts",
        "created": _serialize_datetime(created_dt) if created_dt else "",
        "updated": _serialize_datetime(updated_dt) if updated_dt else "",
        "host_count": host_count,
    }


def serialize_host_system_profile(host):
    system_profile = build_system_profile_from_normalized(host)
    return {"id": serialize_uuid(host.id), "system_profile": system_profile}


def _recursive_casefold(field_data):
    if isinstance(field_data, str):
        return field_data.casefold()
    elif isinstance(field_data, list):
        return [_recursive_casefold(x) for x in field_data]
    else:
        return field_data


def normalize_canonical_facts(data: dict[str, Any]) -> dict[str, Any]:
    """Case-fold nonempty facts for deserialization and ingress batch deduplication."""
    return {field: _recursive_casefold(data[field]) for field in CANONICAL_FACTS_FIELDS if data.get(field)}


def _deserialize_all_canonical_facts(data):
    """
    Deserialize canonical facts: apply case folding, keeping None values.
    """
    return {field: _recursive_casefold(data[field]) if data.get(field) else None for field in CANONICAL_FACTS_FIELDS}


def serialize_canonical_facts(host: Host | LimitedHost, include_none: bool = True) -> dict[str, Any]:
    """
    Serialize canonical facts from a host object to a dictionary.

    Args:
        host: The host object (Host or LimitedHost) to serialize canonical facts from.
        include_none: If True (default), includes all canonical fact fields in the output,
            even when their values are None. If False, only includes fields with non-None values.

    Returns:
        A dictionary containing the serialized canonical facts. Empty lists for
        ip_addresses and mac_addresses are converted to None.
    """
    canonical_facts = {}
    for field in CANONICAL_FACTS_FIELDS:
        value = getattr(host, field, None)
        if isinstance(value, UUID):
            value = serialize_uuid(value)
        elif field in {"ip_addresses", "mac_addresses"} and value == []:
            value = None
        elif field == "insights_id" and value is None and include_none:
            value = DEFAULT_INSIGHTS_ID

        if value is not None or include_none:
            canonical_facts[field] = value
    return canonical_facts


def _deserialize_facts(data):
    facts = {}
    for fact in [] if data is None else data:
        try:
            if fact["namespace"] in facts:
                facts[fact["namespace"]].update(fact["facts"])
            else:
                facts[fact["namespace"]] = fact["facts"]
        except KeyError as e:
            # The facts from the request are formatted incorrectly
            raise InputFormatException(
                "Invalid format of Fact object.  Fact must contain 'namespace' and 'facts' keys."
            ) from e
    return facts


def serialize_facts(facts):
    return [{"namespace": namespace, "facts": facts or {}} for namespace, facts in facts.items()]


def _serialize_datetime(dt):
    return dt.astimezone(UTC).isoformat()


def _serialize_staleness_to_string(dt) -> str:
    """
    This function makes sure a datetime object
    is returned as a string
    """
    if isinstance(dt, str):
        return dt
    return dt.astimezone(UTC).isoformat()


def _deserialize_datetime(s):
    dt = isoparse(s)
    if not dt.tzinfo:
        raise ValueError(f'Timezone not specified in "{s}".')
    return dt.astimezone(UTC)


def serialize_uuid(u):
    return str(u) if u else None


SP_FIELD_SERIALIZERS = {
    "owner_id": serialize_uuid,
    "rhc_client_id": serialize_uuid,
    "rhc_config_state": serialize_uuid,
    "virtual_host_uuid": serialize_uuid,
    "captured_date": _serialize_datetime,
    "last_boot_time": _serialize_datetime,
}


def _deserialize_tags(tags):
    if isinstance(tags, list):
        return _deserialize_tags_list(tags)
    elif isinstance(tags, dict):
        return _deserialize_tags_dict(tags)
    elif tags is None:
        return {}
    else:
        raise ValueError("Tags must be dict, list or None.")


def _deserialize_tags_list(tags):
    deserialized = {}

    for tag_data in tags:
        namespace = Tag.deserialize_namespace(tag_data.get("namespace"))
        if namespace not in deserialized:
            deserialized[namespace] = {}

        key = tag_data.get("key")
        if not key:
            raise ValueError("Key cannot be empty.")

        if key not in deserialized[namespace]:
            deserialized[namespace][key] = []

        value = tag_data.get("value")
        if value and value not in deserialized[namespace][key]:
            deserialized[namespace][key].append(value)

    return deserialized


def _deserialize_tags_dict(tags):
    deserialized_tags = {}

    for namespace, tags_ns in tags.items():
        deserialized_namespace = Tag.deserialize_namespace(namespace)
        if deserialized_namespace not in deserialized_tags:
            deserialized_tags[deserialized_namespace] = {}
        deserialized_tags_ns = deserialized_tags[deserialized_namespace]

        if not tags_ns:
            continue

        for key, values in tags_ns.items():
            if not key:
                raise ValueError("Key cannot be empty.")

            if key not in deserialized_tags_ns:
                deserialized_tags_ns[key] = []
            deserialized_tags_key = deserialized_tags_ns[key]

            if not values:
                continue

            for value in values:
                if value and value not in deserialized_tags_key:
                    deserialized_tags_key.append(value)

    return deserialized_tags


def _serialize_tags(tags):
    return [tag.data() for tag in Tag.create_tags_from_nested(tags)]


def serialize_staleness_response(staleness):
    return {
        "id": serialize_uuid(staleness.id),
        "org_id": staleness.org_id,
        "conventional_time_to_stale": staleness.conventional_time_to_stale,
        "conventional_time_to_stale_warning": staleness.conventional_time_to_stale_warning,
        "conventional_time_to_delete": staleness.conventional_time_to_delete,
        "immutable_time_to_stale": staleness.conventional_time_to_stale,
        "immutable_time_to_stale_warning": staleness.conventional_time_to_stale_warning,
        "immutable_time_to_delete": staleness.conventional_time_to_delete,
        "created": _serialize_datetime(staleness.created_on) if staleness.created_on is not None else None,
        "updated": _serialize_datetime(staleness.modified_on) if staleness.modified_on is not None else None,
    }


def serialize_view(view: InventoryView, user_id: str) -> dict:
    return {
        "id": serialize_uuid(view.id),
        "org_id": view.org_id,
        "name": view.name,
        "description": view.description,
        "is_system_view": view.is_system_view,
        "configuration": view.configuration,
        "org_wide": view.org_wide,
        "is_owner": view.created_by == user_id,
        "created_by": view.created_by,
        "created_at": _serialize_datetime(view.created_on) if view.created_on else None,
        "updated_at": _serialize_datetime(view.modified_on) if view.modified_on else None,
    }


def serialize_staleness_to_dict(staleness_obj) -> dict:
    """
    This function serialize a staleness object
    to a simple dictionary. This contains less information
    """
    return {
        "conventional_time_to_stale": staleness_obj.conventional_time_to_stale,
        "conventional_time_to_stale_warning": staleness_obj.conventional_time_to_stale_warning,
        "conventional_time_to_delete": staleness_obj.conventional_time_to_delete,
    }


def _sanitize_workloads_none_values(system_profile: dict) -> dict:
    """
    Remove None values from workloads.* sub-fields to comply with OpenAPI spec.

    Workloads sub-fields are defined as non-nullable strings in the schema; null values
    in the database would otherwise cause OpenAPI validation failures in API responses
    and Kafka events.
    """
    workloads = system_profile.get("workloads")
    if not workloads:
        return system_profile

    for workload_data in workloads.values():
        if not isinstance(workload_data, dict):
            continue
        none_keys = [key for key, value in workload_data.items() if value is None]
        for key in none_keys:
            del workload_data[key]

    return system_profile


def _map_host_type_for_backward_compatibility(host_type: str | None) -> str:
    """
    Map host_type values for backward compatibility with downstream apps.

    Downstream applications only recognize 'edge' as a special value.
    All other values (bootc, conventional, cluster) should be mapped to empty string
    to maintain backward compatibility.

    Args:
        host_type: The host_type value from the database/system profile

    Returns:
        str: Backward-compatible host_type value:
            - "edge" for actual edge systems (only explicit "edge")
            - "" (empty string) for all other types (bootc, conventional, cluster, etc.)

    Note:
        This mapping is only applied to Kafka events, not API responses.
        API responses return the actual database values.
    """
    return "edge" if host_type == "edge" else ""


def _full_per_reporter_staleness_dict(
    host: Host,
    staleness: Any,
    stored_value: str,
) -> dict[str, Any]:
    if isinstance(stored_value, dict):
        return stored_value
    last_check_in_dt = _deserialize_datetime(stored_value)
    ts = _get_staleness_timestamps(host, staleness, last_check_in=last_check_in_dt)
    return {
        "last_check_in": _serialize_staleness_to_string(last_check_in_dt),
        "stale_timestamp": _serialize_staleness_to_string(ts["stale_timestamp"]),
        "stale_warning_timestamp": _serialize_staleness_to_string(ts["stale_warning_timestamp"]),
        "culled_timestamp": _serialize_staleness_to_string(ts["deletion_timestamp"]),
        "check_in_succeeded": True,
    }


def _serialize_per_reporter_staleness(host, staleness):
    """
    Serialize per_reporter_staleness for API/event output.

    Staleness timestamps are computed from org staleness + host.
    """
    return {
        reporter: _full_per_reporter_staleness_dict(host, staleness, stored)
        for reporter, stored in host.per_reporter_staleness.items()
    }


def build_rhel_version_str(system_profile: dict) -> str:
    os = system_profile.get("operating_system")
    if os and os.get("name", "").lower() == "rhel":
        major = os.get("major")
        minor = os.get("minor")
        return f"{major}.{minor}"
    return ""


def serialize_host_with_params(host, additional_fields=tuple(), system_profile_fields=None):
    identity = get_current_identity()
    staleness = get_staleness_obj(identity.org_id)
    return serialize_host(host, staleness, False, additional_fields, system_profile_fields)
