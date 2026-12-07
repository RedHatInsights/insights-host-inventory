from __future__ import annotations

import threading
from collections.abc import Mapping

from flask_unleash import Unleash

from app.logging import get_logger

UNLEASH = Unleash()
logger = get_logger(__name__)
_shutdown_registered = False

FLAG_INVENTORY_API_READ_ONLY = "hbi.api.read-only"
FLAG_RBAC_WORKSPACES = "platform.rbac.workspaces"
FLAG_RBAC_V2 = "hbi.rbac-v2"
FLAG_INVENTORY_USE_NEW_SYSTEM_PROFILE_TABLES = "hbi.use_new_system_profile_tables"
FLAG_INVENTORY_REJECT_RHSM_PAYLOADS = "hbi.api.reject-rhsm-payloads"
FLAG_INVENTORY_KESSEL_FORCE_SINGLE_CHECKS_FOR_BULK = "hbi.api.kessel-force-single-checks-for-bulk"
FLAG_INVENTORY_FLATTENED_PER_REPORTER_STALENESS = "hbi.flattened_per_reporter_staleness"
FLAG_HBI_INVENTORY_VIEWS_RBAC = "hbi.inventory-views-rbac"
FLAG_HBI_DEDUP_IGNORE_INSIGHTS_ID = "hbi.api.dedup-ignore-insights-id"

FLAG_FALLBACK_VALUES = {
    FLAG_INVENTORY_API_READ_ONLY: False,
    FLAG_RBAC_WORKSPACES: False,
    FLAG_RBAC_V2: False,
    FLAG_INVENTORY_USE_NEW_SYSTEM_PROFILE_TABLES: False,
    FLAG_INVENTORY_REJECT_RHSM_PAYLOADS: False,
    FLAG_INVENTORY_KESSEL_FORCE_SINGLE_CHECKS_FOR_BULK: False,
    FLAG_INVENTORY_FLATTENED_PER_REPORTER_STALENESS: False,
    FLAG_HBI_INVENTORY_VIEWS_RBAC: False,
    FLAG_HBI_DEDUP_IGNORE_INSIGHTS_ID: False,
}


class SchemaStrategy:
    """
    Custom strategy for unleashclient 6.x+
    In version 6.x, custom strategies must implement an apply method
    that takes two parameters: parameters (dict) and context (dict)
    """

    def apply(self, parameters: dict, context: dict) -> bool:
        """
        Evaluate the strategy based on parameters and context.

        Args:
            parameters: Strategy parameters from Unleash (e.g., {"schema-name": "schema1,schema2"})
            context: Context from the application (e.g., {"schema": "schema1"})

        Returns:
            bool: True if the strategy condition is met, False otherwise
        """
        default_value = False
        if "schema" in context and context["schema"] is not None:
            # Parse schema names from parameters
            schema_names = parameters.get("schema-name", "").split(",")
            default_value = context["schema"] in schema_names
        return default_value


def init_unleash_app(app):
    global _shutdown_registered

    # Re-initializing replaces UNLEASH.client, so stop the existing client's scheduler first;
    # otherwise it would keep running and never be shut down.
    shutdown_unleash()
    UNLEASH.init_app(app)

    # Unleash runs its jobs on a daemon APScheduler thread. At interpreter exit, concurrent.futures
    # shuts down all thread pools before joining non-daemon threads, so that scheduler thread keeps
    # firing and logs "cannot schedule new futures after shutdown". threading._register_atexit
    # callbacks run in reverse registration order, so this runs before concurrent.futures' own
    # hook; a regular atexit.register would run too late.
    if not _shutdown_registered:
        threading._register_atexit(shutdown_unleash)
        _shutdown_registered = True


def shutdown_unleash():
    if UNLEASH.client:
        try:
            UNLEASH.client.destroy()
        except Exception:
            logger.exception("Error shutting down Unleash client")


# Raise an error if the toggle is not found on the configured Unleash server.
# Without this fallback function, is_enabled just returns False without error.
def custom_fallback(feature_name: str, context: dict) -> bool:  # noqa: ARG001, required by UnleashClient
    raise ConnectionError(f"Could not contact Unleash server, or feature toggle {feature_name} not found.")


def _build_flag_context(org_id: str) -> dict[str, str]:
    """
    Build a feature flag context for org-specific targeting.

    This centralizes the flag context construction to ensure consistency
    across all feature flag checks that use org-specific targeting.

    Args:
        org_id: The organization ID to use for targeting

    Returns:
        A dictionary with orgId key for Unleash's org-specific targeting
    """
    return {"orgId": org_id}


# Gets a feature flag's value from Unleash, if available.
# Accepts a string with the name of the feature flag.
# Returns a tuple containing the flag's value and whether or not the fallback value was used.
def get_flag_value_and_fallback(flag_name: str, context: Mapping[str, str]) -> tuple[bool, bool]:
    # Get flag name and default to fallback value
    flag_value = FLAG_FALLBACK_VALUES[flag_name]
    using_fallback = True

    # Attempt to get the feature flag via Unleash
    try:
        if UNLEASH.client:
            flag_value = UNLEASH.client.is_enabled(flag_name, context=context, fallback_function=custom_fallback)
            using_fallback = False
    except ConnectionError:
        # Either Unleash wasn't initialized, or there was a connection error.
        # Default to the fallback value.
        logger.warning(
            f"Either could not connect to Unleash server, or feature toggle {flag_name} not found."
            f"Falling back to default value of {flag_value}"
        )

    return flag_value, using_fallback


# Gets a feature flag's value from Unleash, if available.
# Accepts a string with the name of the feature flag.
# Returns the value of the feature flag, whether it's the fallback or real value.
def get_flag_value(flag_name: str, org_id: str) -> bool:
    return get_flag_value_and_fallback(flag_name, _build_flag_context(org_id))[0]
