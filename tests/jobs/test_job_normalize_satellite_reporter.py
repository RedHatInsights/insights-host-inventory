import json
import logging
from datetime import UTC
from datetime import datetime
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from app.models import Host
from app.models import db
from jobs.normalize_satellite_reporter import normalize_satellite_reporter
from jobs.normalize_satellite_reporter import run

_logger = logging.getLogger("test_normalize_satellite_reporter")

OLD = "Satellite"
NEW = "satellite"
EARLIER = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
LATER = datetime(2026, 2, 1, tzinfo=UTC).isoformat()


def _config(batch_size=500, dry_run=False):
    config = MagicMock()
    config.script_chunk_size = batch_size
    config.dry_run = dry_run
    return config


def _set_raw(host_id, org_id, *, reporter, display_name_reporter, staleness):
    """Write legacy values directly, bypassing the ORM validators/helpers."""
    db.session.execute(
        text(
            """
            UPDATE hbi.hosts
            SET reporter = :reporter,
                display_name_reporter = :dnr,
                per_reporter_staleness = CAST(:staleness AS jsonb),
                reporters = ARRAY(SELECT jsonb_object_keys(CAST(:staleness AS jsonb)) ORDER BY 1)
            WHERE id = :id AND org_id = :org_id
            """
        ),
        {
            "reporter": reporter,
            "dnr": display_name_reporter,
            "staleness": json.dumps(staleness),
            "id": host_id,
            "org_id": org_id,
        },
    )
    db.session.commit()


def _reload(host_id, org_id):
    db.session.expire_all()
    return db.session.query(Host).filter_by(id=host_id, org_id=org_id).one()


def test_renames_all_reporter_fields(flask_app, db_create_host):
    with flask_app.app.app_context():
        host = db_create_host()
        _set_raw(
            host.id, host.org_id, reporter=OLD, display_name_reporter=OLD, staleness={OLD: EARLIER, "puptoo": LATER}
        )

        assert normalize_satellite_reporter(db.session, _logger, _config()) == 1

        host = _reload(host.id, host.org_id)
        assert host.reporter == NEW
        assert host.display_name_reporter == NEW
        assert host.per_reporter_staleness == {NEW: EARLIER, "puptoo": LATER}
        assert host.reporters == sorted([NEW, "puptoo"])


def test_merges_with_existing_lowercase_key_keeping_latest(flask_app, db_create_host):
    with flask_app.app.app_context():
        newer_upper = db_create_host()
        newer_lower = db_create_host()
        _set_raw(
            newer_upper.id,
            newer_upper.org_id,
            reporter=OLD,
            display_name_reporter=None,
            staleness={OLD: LATER, NEW: EARLIER},
        )
        _set_raw(
            newer_lower.id,
            newer_lower.org_id,
            reporter=NEW,
            display_name_reporter=None,
            staleness={OLD: EARLIER, NEW: LATER},
        )

        normalize_satellite_reporter(db.session, _logger, _config())

        assert _reload(newer_upper.id, newer_upper.org_id).per_reporter_staleness == {NEW: LATER}
        assert _reload(newer_lower.id, newer_lower.org_id).per_reporter_staleness == {NEW: LATER}
        assert _reload(newer_upper.id, newer_upper.org_id).reporters == [NEW]


def test_only_touches_exact_old_value(flask_app, db_create_host):
    with flask_app.app.app_context():
        clean = db_create_host()
        other = db_create_host()
        _set_raw(clean.id, clean.org_id, reporter=NEW, display_name_reporter=NEW, staleness={NEW: EARLIER})
        _set_raw(
            other.id, other.org_id, reporter="puptoo", display_name_reporter="puptoo", staleness={"puptoo": EARLIER}
        )
        modified_on = _reload(clean.id, clean.org_id).modified_on

        assert normalize_satellite_reporter(db.session, _logger, _config()) == 0

        assert _reload(clean.id, clean.org_id).modified_on == modified_on
        assert _reload(other.id, other.org_id).reporter == "puptoo"


def test_only_reporter_column_has_old_value(flask_app, db_create_host):
    with flask_app.app.app_context():
        host = db_create_host()
        _set_raw(host.id, host.org_id, reporter=OLD, display_name_reporter="puptoo", staleness={NEW: EARLIER})

        assert normalize_satellite_reporter(db.session, _logger, _config()) == 1

        host = _reload(host.id, host.org_id)
        assert host.reporter == NEW
        assert host.display_name_reporter == "puptoo"
        assert host.per_reporter_staleness == {NEW: EARLIER}


def test_does_not_change_modified_on(flask_app, db_create_host):
    with flask_app.app.app_context():
        host = db_create_host()
        _set_raw(host.id, host.org_id, reporter=OLD, display_name_reporter=OLD, staleness={OLD: EARLIER})
        modified_on = _reload(host.id, host.org_id).modified_on

        normalize_satellite_reporter(db.session, _logger, _config())

        assert _reload(host.id, host.org_id).modified_on == modified_on


def test_multiple_batches_across_orgs(flask_app, db_create_host):
    with flask_app.app.app_context():
        hosts = [db_create_host(extra_data={"org_id": f"sat-org-{i % 3}"}) for i in range(7)]
        for h in hosts:
            _set_raw(h.id, h.org_id, reporter=OLD, display_name_reporter=OLD, staleness={OLD: EARLIER})

        assert normalize_satellite_reporter(db.session, _logger, _config(batch_size=2)) == 7

        for h in hosts:
            assert _reload(h.id, h.org_id).reporter == NEW
        count = db.session.execute(text("SELECT COUNT(*) FROM hbi.hosts WHERE reporter = 'Satellite'")).scalar()
        assert count == 0


def test_dry_run_makes_no_changes(flask_app, db_create_host):
    with flask_app.app.app_context():
        host = db_create_host()
        _set_raw(host.id, host.org_id, reporter=OLD, display_name_reporter=OLD, staleness={OLD: EARLIER})

        assert normalize_satellite_reporter(db.session, _logger, _config(dry_run=True), dry_run=True) == 0

        host = _reload(host.id, host.org_id)
        assert host.reporter == OLD
        assert host.per_reporter_staleness == {OLD: EARLIER}


def test_is_idempotent(flask_app, db_create_host):
    with flask_app.app.app_context():
        host = db_create_host()
        _set_raw(host.id, host.org_id, reporter=OLD, display_name_reporter=OLD, staleness={OLD: EARLIER})

        assert normalize_satellite_reporter(db.session, _logger, _config()) == 1
        assert normalize_satellite_reporter(db.session, _logger, _config()) == 0


def test_run_rolls_back_and_raises_on_error(flask_app):
    session = MagicMock()
    session.execute.side_effect = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        run(_config(), _logger, session, flask_app)
    session.rollback.assert_called()
    session.close.assert_called()
