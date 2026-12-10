#!/usr/bin/env python3
"""
Normalize the legacy "Satellite" (capitalized) reporter to "satellite" in hbi.hosts.

The reporter name appears in four places on a host row, all of which are updated together:

- ``reporter``                 (text)
- ``display_name_reporter``    (text)
- ``per_reporter_staleness``   (JSONB, reporter name is the key)
- ``reporters``                (text[], derived from the ``per_reporter_staleness`` keys)

If a host already has a lowercase ``satellite`` key in ``per_reporter_staleness``, the two entries
are merged, keeping the most recent timestamp.

``modified_on`` is intentionally left untouched and no events are produced: this is a data
cleanup, not a host change.

Rows are processed in keyset-paginated batches over the primary key (org_id, id), so the table is
scanned once and each batch is a short transaction.
"""

import os
import sys
from functools import partial
from logging import Logger

from connexion import FlaskApp
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import Config
from app.environment import RuntimeEnvironment
from app.logging import get_logger
from app.models.constants import INVENTORY_SCHEMA
from jobs.common import excepthook
from jobs.common import job_setup
from lib.db import session_guard

PROMETHEUS_JOB = "normalize_satellite_reporter"
LOGGER_NAME = "normalize_satellite_reporter"
RUNTIME_ENVIRONMENT = RuntimeEnvironment.JOB
SUSPEND_JOB = os.environ.get("SUSPEND_JOB", "true").lower() == "true"

OLD_REPORTER = "Satellite"
NEW_REPORTER = "satellite"

# Smallest possible (org_id, id) key; used to start the keyset pagination.
_START_ORG_ID = ""
_START_HOST_ID = "00000000-0000-0000-0000-000000000000"

_NEEDS_UPDATE = """
    (
        reporter = :old
        OR display_name_reporter = :old
        OR per_reporter_staleness ? :old
        OR reporters @> ARRAY[CAST(:old AS varchar)]
    )
"""


def _count_affected_rows(session: Session) -> int:
    count_sql = f"SELECT COUNT(*) FROM {INVENTORY_SCHEMA}.hosts WHERE {_NEEDS_UPDATE}"
    return session.execute(text(count_sql), {"old": OLD_REPORTER}).scalar() or 0


def _update_batch(session: Session, last_key: tuple[str, str], batch_size: int) -> list[tuple[str, str]]:
    """
    Normalize one batch of hosts whose (org_id, id) is greater than ``last_key``.

    Returns the (org_id, id) keys of the rows updated, so the caller can advance the cursor.
    """
    # The merged per_reporter_staleness is computed once in the CTE and reused for the derived
    # `reporters` array. When both spellings exist, the entry with the latest timestamp wins.
    update_sql = f"""
        WITH batch AS (
            SELECT
                org_id,
                id,
                CASE
                    WHEN per_reporter_staleness ? :old THEN
                        (per_reporter_staleness - :old) || jsonb_build_object(
                            CAST(:new AS text),
                            CASE
                                WHEN per_reporter_staleness ? :new
                                    AND (per_reporter_staleness ->> :new)::timestamptz
                                        >= (per_reporter_staleness ->> :old)::timestamptz
                                THEN per_reporter_staleness ->> :new
                                ELSE per_reporter_staleness ->> :old
                            END
                        )
                    ELSE per_reporter_staleness
                END AS merged_staleness
            FROM {INVENTORY_SCHEMA}.hosts
            WHERE (org_id, id) > (:last_org_id, CAST(:last_id AS uuid))
                AND {_NEEDS_UPDATE}
            ORDER BY org_id, id
            LIMIT :batch_size
        )
        UPDATE {INVENTORY_SCHEMA}.hosts h
        SET
            reporter = CASE WHEN h.reporter = :old THEN :new ELSE h.reporter END,
            display_name_reporter = CASE
                WHEN h.display_name_reporter = :old THEN :new ELSE h.display_name_reporter
            END,
            per_reporter_staleness = b.merged_staleness,
            reporters = ARRAY(SELECT jsonb_object_keys(b.merged_staleness) ORDER BY 1)
        FROM batch b
        WHERE h.org_id = b.org_id AND h.id = b.id
        RETURNING h.org_id, h.id
    """
    result = session.execute(
        text(update_sql),
        {
            "old": OLD_REPORTER,
            "new": NEW_REPORTER,
            "last_org_id": last_key[0],
            "last_id": last_key[1],
            "batch_size": batch_size,
        },
    )
    return [(row.org_id, str(row.id)) for row in result]


def normalize_satellite_reporter(session: Session, logger: Logger, config: Config, dry_run: bool = False) -> int:
    batch_size = config.script_chunk_size

    logger.info(f"Batch size: {batch_size}")
    logger.info(f"Dry run mode: {dry_run}")

    total_to_update = _count_affected_rows(session)
    logger.info(f"Found {total_to_update} hosts with reporter '{OLD_REPORTER}'")

    if dry_run:
        logger.info(f"[DRY RUN] Would rename '{OLD_REPORTER}' to '{NEW_REPORTER}' on {total_to_update} hosts")
        return 0

    total_updated = 0
    batch_num = 0
    last_key = (_START_ORG_ID, _START_HOST_ID)

    while True:
        batch_num += 1
        with session_guard(session, close=False):
            updated_keys = _update_batch(session, last_key, batch_size)

        if not updated_keys:
            logger.info("No more hosts to update")
            break

        total_updated += len(updated_keys)
        last_key = max(updated_keys)
        logger.info(
            f"Batch {batch_num} complete: updated {len(updated_keys)} hosts ({total_updated}/{total_to_update} total)"
        )

    logger.info(f"Reporter normalization complete: updated {total_updated} hosts")
    return total_updated


def run(config: Config, logger: Logger, session: Session, application: FlaskApp) -> None:
    dry_run = config.dry_run

    try:
        with application.app.app_context():
            logger.info(f"Starting job: normalize reporter '{OLD_REPORTER}' -> '{NEW_REPORTER}'")
            if dry_run:
                logger.info("DRY RUN MODE - No changes will be made to the database")

            normalize_satellite_reporter(session, logger, config, dry_run)
    except Exception:
        logger.exception("A critical error occurred during the Satellite reporter normalization job")
        session.rollback()
        raise
    finally:
        logger.info("Closing database session")
        session.close()


if __name__ == "__main__":
    logger = get_logger(LOGGER_NAME)

    if SUSPEND_JOB:
        logger.info("SUSPEND_JOB is set to true; exiting job")
        sys.exit(0)

    job_type = "Normalize Satellite reporter"
    sys.excepthook = partial(excepthook, logger, job_type)

    config, session, _, _, _, application = job_setup((), PROMETHEUS_JOB)

    try:
        run(config, logger, session, application)
    except Exception as e:
        logger.exception(f"Job failed: {e}")
        sys.exit(1)
