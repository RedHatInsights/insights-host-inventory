from prometheus_client import Counter
from prometheus_client import Gauge
from prometheus_client import Info
from prometheus_client import Summary

from app.common import get_build_version

common_message_parsing_time = Summary(
    "inventory_common_message_parsing_seconds", "Time spent parsing common inventory messages"
)
common_message_parsing_failure = Counter(
    "inventory_common_message_parsing_failures",
    "Total amount of failures parsing common inventory messages",
    ["cause"],
)
ingress_message_parsing_time = Summary(
    "inventory_ingress_message_parsing_seconds", "Time spent parsing a message from the ingress queue"
)
ingress_message_parsing_failure = Counter(
    "inventory_ingress_message_parsing_failures", "Total amount of failures parsing ingress messages", ["cause"]
)
add_host_success = Counter(
    "inventory_ingress_add_host_successes", "Total amount of successfully added hosts", ["result", "reporter"]
)
add_host_failure = Counter(
    "inventory_ingress_add_host_failures", "Total amount of failures adding hosts", ["cause", "reporter"]
)
update_system_profile_success = Counter(
    "inventory_ingress_update_system_profile_successes", "Total amount of successfully updated system profiles"
)
update_system_profile_failure = Counter(
    "inventory_ingress_update_system_profile_failures", "Total amount of failures updating system profiles", ["cause"]
)
ingress_message_handler_success = Counter(
    "inventory_ingress_message_handler_successes",
    "Total amount of successfully handled messages from the ingress queue",
)
ingress_message_handler_failure = Counter(
    "inventory_ingress_message_handler_failures", "Total amount of failures handling messages from the ingress queue"
)
ingress_message_handler_time = Summary(
    "inventory_ingress_message_handler_seconds", "Total time spent handling messages from the ingress queue"
)
ingress_batched_host_insert_time = Summary(
    "inventory_ingress_batched_host_insert_seconds",
    "Time spent flushing new hosts whose inserts were batched within an ingress message batch",
)
ingress_batched_host_insert_size = Summary(
    "inventory_ingress_batched_host_insert_size", "Number of new hosts written by each batched insert flush"
)
consumed_message_size = Summary("inventory_consumed_message_size", "Size of incoming messages in bytes")
produced_message_size = Summary("inventory_produced_message_size", "Size of outgoing messages in bytes")
produce_large_message_failure = Counter(
    "inventory_produce_large_message_failures", "Total amount of failures producing messages due to their size"
)
version = Info("inventory_mq_service_version", "Build version for the inventory message queue service")
version.info({"version": get_build_version()})
event_producer_success = Counter(
    "inventory_event_producer_successes", "Total amount of messages successfully written", ["event_type", "topic"]
)
event_producer_failure = Counter(
    "inventory_event_producer_failures", "Total amount of failures while writing messages", ["event_type", "topic"]
)
event_serialization_time = Summary(
    "inventory_event_serialization_seconds", "Time spent parsing a message", ["event_type"]
)
notification_event_producer_success = Counter(
    "notification_event_producer_successes",
    "Total amount of notification messages successfully written",
    ["notification_type", "topic"],
)
notification_event_producer_failure = Counter(
    "notification_event_producer_failures",
    "Total amount of failures while writing notification messages",
    ["notification_type", "topic"],
)
notification_serialization_time = Summary(
    "notification_serialization_seconds", "Time spent parsing a notification message", ["notification_type"]
)
rbac_fetching_failure = Counter("inventory_rbac_fetching_failures", "Total amount of failures fetching RBAC data")
rbac_access_denied = Counter(
    "inventory_rbac_access_denied", "Total amount of failures authorizing with RBAC", ["required_permission"]
)
db_communication_error = Counter(
    "inventory_mq_db_communication_error",
    "Total number of connection errors between inventory-mq and the DB",
    ["id", "reporter"],
)
export_service_message_parsing_time = Summary(
    "inventory_export_service_message_parsing_seconds", "Time spent parsing a message from the export service"
)
export_service_message_parsing_failure = Counter(
    "inventory_export_service_message_parsing_failures",
    "Total amount of failures parsing export service messages",
    ["cause"],
)

export_service_message_handler_success = Counter(
    "export_service_message_handler_successes",
    "Total amount of successfully handled messages from the export service queue",
)

export_service_message_handler_failure = Counter(
    "export_service_message_handler_failures",
    "Total amount of failures handling messages from the export service queue",
)
export_service_message_handler_time = Summary(
    "export_service_message_handler_seconds", "Total time spent handling messages from the export service queue"
)

# Host App Data metrics
host_app_message_handler_time = Summary(
    "inventory_host_app_message_handler_seconds", "Total time spent handling host app data messages"
)
host_app_data_message_parsing_time = Summary(
    "inventory_host_app_data_message_parsing_seconds", "Time spent parsing a host app data message"
)
host_app_data_processing_success = Counter(
    "inventory_host_app_data_processing_successes",
    "Total number of host app data records successfully processed",
    ["application"],
)
host_app_data_failure = Counter(
    "inventory_host_app_data_failures",
    "Total number of host app data failures (parsing, validation, processing)",
    ["application", "reason"],
)
host_app_data_last_processed_timestamp = Gauge(
    "inventory_host_app_data_last_processed_timestamp",
    "Unix timestamp of the last successfully processed message for each application",
    ["application"],
)
