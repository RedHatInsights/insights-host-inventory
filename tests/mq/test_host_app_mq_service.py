from __future__ import annotations

import json
from datetime import UTC
from datetime import datetime
from unittest.mock import patch

import pytest
from datagen_utils import HOST_APP_SAMPLE_DATA
from datagen_utils import generate_host_app_data
from marshmallow import ValidationError

from app.exceptions import InputFormatException
from app.exceptions import ValidationException
from app.models import db
from app.models.host_app_data import HostAppDataAdvisor
from app.models.host_app_data import HostAppDataCompliance
from app.models.host_app_data import HostAppDataMalware
from app.models.host_app_data import HostAppDataPatch
from app.models.host_app_data import HostAppDataRemediations
from app.models.host_app_data import HostAppDataVulnerability
from app.queue.enums import ConsumerApplication
from lib import host_app_repository
from tests.helpers.mq_utils import FakeMessage
from tests.helpers.test_utils import generate_uuid

# Mapping from app name to (ConsumerApplication enum, DB model class)
_APP_META: dict[str, tuple[ConsumerApplication, type]] = {
    "advisor": (ConsumerApplication.ADVISOR, HostAppDataAdvisor),
    "vulnerability": (ConsumerApplication.VULNERABILITY, HostAppDataVulnerability),
    "patch": (ConsumerApplication.PATCH, HostAppDataPatch),
    "remediations": (ConsumerApplication.REMEDIATIONS, HostAppDataRemediations),
    "compliance": (ConsumerApplication.COMPLIANCE, HostAppDataCompliance),
    "malware": (ConsumerApplication.MALWARE, HostAppDataMalware),
}

# Application test data configuration: (app_enum, model_class, sample_data, fields_to_verify)
# sample_data includes timestamps (for Kafka messages); fields_to_verify uses the
# static subset from HOST_APP_SAMPLE_DATA (no timestamps) for deterministic assertions.
APPLICATION_TEST_DATA = [
    pytest.param(
        enum,
        model_class,
        generate_host_app_data(app_name),
        HOST_APP_SAMPLE_DATA[app_name],
        id=app_name,
    )
    for app_name, (enum, model_class) in _APP_META.items()
]


def create_host_app_message(
    org_id: str,
    host_id: str,
    data: dict,
    timestamp: str | None = None,  # noqa: ARG001
):
    """Helper function to create a valid host app data message.

    This helper returns only the message body - tests must pass application/request_id as context kwargs.
    """
    if timestamp is None:
        timestamp = datetime.now(UTC).isoformat()

    return {
        "org_id": org_id,
        "timestamp": timestamp,
        "hosts": [{"id": host_id, "data": data}],
    }


@pytest.mark.parametrize("all_rejected", [False, True])
def test_host_app_rejection_preserves_healthy_messages_and_offsets(
    all_rejected, host_app_consumer, db_create_host, mocker
):
    rejected, healthy = db_create_host(), db_create_host()
    rejected_id, healthy_id = rejected.id, healthy.id
    data = generate_host_app_data("advisor")
    rejected_data = {**data, "recommendations": 2**40}
    payloads = [create_host_app_message(rejected.org_id, str(rejected_id), rejected_data)]
    if not all_rejected:
        payloads.append(create_host_app_message(healthy.org_id, str(healthy_id), data))

    kafka = host_app_consumer.consumer
    kafka.consume.return_value = [
        FakeMessage(message=json.dumps(payload), headers=[("application", b"advisor")]) for payload in payloads
    ]
    host_app_consumer.event_loop(mocker.Mock(side_effect=[False, True]))

    expected_ids = [] if all_rejected else [healthy_id]
    assert [row.host_id for row in HostAppDataAdvisor.query.all()] == expected_ids
    kafka.commit.assert_called_once_with(asynchronous=False)


@pytest.mark.parametrize("stage", ["validation", "write"])
def test_unexpected_host_app_failure_rolls_back_batch(stage, host_app_consumer, db_create_host, mocker):
    healthy, failed = db_create_host(), db_create_host()
    failed_id = failed.id
    data = generate_host_app_data("advisor")
    payloads = [
        create_host_app_message(healthy.org_id, str(healthy.id), data),
        create_host_app_message(failed.org_id, str(failed_id), data),
    ]
    error = RuntimeError("projection failed")

    if stage == "validation":
        _, schema_class = host_app_consumer.APPLICATION_MAP[ConsumerApplication.ADVISOR]
        load = schema_class.load
        mocker.patch.object(schema_class, "load", autospec=True, side_effect=[load(schema_class(), data), error])
    else:
        original_upsert = host_app_repository.upsert_host_app_data

        def upsert(**kwargs):
            result = original_upsert(**kwargs)
            if failed_id in result:
                raise error
            return result

        mocker.patch.object(host_app_repository, "upsert_host_app_data", side_effect=upsert)

    kafka = host_app_consumer.consumer
    kafka.consume.return_value = [
        FakeMessage(message=json.dumps(payload), headers=[("application", b"advisor")]) for payload in payloads
    ]
    with pytest.raises(RuntimeError, match="projection failed"):
        host_app_consumer.event_loop(mocker.Mock(side_effect=[False, True]))

    assert HostAppDataAdvisor.query.count() == 0
    kafka.commit.assert_not_called()


class TestHostAppMessageConsumerValidation:
    """Test validation logic for HostAppMessageConsumer."""

    def test_missing_application_field(self, host_app_consumer):
        """Test that missing application header raises ValidationException."""
        message = {
            "org_id": "test-org-id",
            "timestamp": datetime.now(UTC).isoformat(),
            "hosts": [],
        }

        # Pass empty headers - simulates missing Kafka header
        with pytest.raises(ValidationException, match="Missing 'application'"):
            host_app_consumer.handle_message(json.dumps(message), headers=[])

    def test_unknown_application(self, host_app_consumer):
        """Test that unknown application raises ValidationException."""
        message = create_host_app_message(org_id="test-org-id", host_id=generate_uuid(), data={})

        headers = [
            ("application", b"unknown_app"),
            ("request_id", generate_uuid().encode("utf-8")),
        ]
        with pytest.raises(ValidationException, match="is not a valid ConsumerApplication"):
            host_app_consumer.handle_message(json.dumps(message), headers=headers)

    def test_invalid_message_format(self, host_app_consumer):
        """Test that invalid JSON raises exception."""
        headers = [("application", b"advisor"), ("request_id", b"test-123")]
        with pytest.raises(Exception):  # noqa: B017
            host_app_consumer.handle_message("invalid json", headers=headers)

    def test_missing_required_fields(self, host_app_consumer):
        """Test that missing required fields raises ValidationError."""
        message = {
            # Missing org_id, timestamp, and hosts
        }

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        with pytest.raises(ValidationError):
            host_app_consumer.handle_message(json.dumps(message), headers=headers)

    def test_empty_org_id_raises_validation_error(self, host_app_consumer):
        """Test that an empty org_id is rejected during schema validation."""
        message = create_host_app_message(org_id="", host_id=generate_uuid(), data={"cves_by_severity_total": 0})

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        with pytest.raises(ValidationError, match="org_id"):
            host_app_consumer.handle_message(json.dumps(message), headers=headers)


class TestHostAppMessageConsumerAllApplications:
    """Test HostAppMessageConsumer with all application types using parametrized tests."""

    @pytest.mark.parametrize("app_name,model_class,sample_data,fields_to_verify", APPLICATION_TEST_DATA)
    def test_upsert_new_record(
        self, host_app_consumer, db_create_host, app_name, model_class, sample_data, fields_to_verify
    ):
        """Test inserting new data for all application types."""
        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        message = create_host_app_message(org_id=org_id, host_id=host_id, data=sample_data)

        headers = [("application", app_name.encode("utf-8")), ("request_id", generate_uuid().encode("utf-8"))]
        result = host_app_consumer.handle_message(json.dumps(message), headers=headers)

        app_data = db.session.query(model_class).filter_by(org_id=org_id, host_id=host.id).first()

        assert app_data is not None
        # Verify all specified fields
        for field_name, expected_value in fields_to_verify.items():
            assert getattr(app_data, field_name) == expected_value
        # Advisor has last_updated field
        if hasattr(app_data, "last_updated"):
            assert app_data.last_updated is not None
        assert result is not None

    @pytest.mark.parametrize("app_name,model_class,sample_data,fields_to_verify", APPLICATION_TEST_DATA)
    def test_upsert_update_record(
        self, host_app_consumer, db_create_host, app_name, model_class, sample_data, fields_to_verify
    ):
        """Test updating existing data for all application types."""
        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        # Insert initial data
        message1 = create_host_app_message(org_id=org_id, host_id=host_id, data=sample_data)
        headers = [("application", app_name.encode("utf-8")), ("request_id", generate_uuid().encode("utf-8"))]
        host_app_consumer.handle_message(json.dumps(message1), headers=headers)

        # Create updated data by modifying numeric fields or using different values
        updated_data = sample_data.copy()
        for key, value in updated_data.items():
            if isinstance(value, int):
                updated_data[key] = value + 5
            elif isinstance(value, str) and key not in ["last_scan", "last_status"]:
                updated_data[key] = f"updated_{value}"

        # Update with new data
        message2 = create_host_app_message(org_id=org_id, host_id=host_id, data=updated_data)
        headers2 = [("application", app_name.encode("utf-8")), ("request_id", generate_uuid().encode("utf-8"))]
        host_app_consumer.handle_message(json.dumps(message2), headers=headers2)

        # Verify the record was updated
        app_data = db.session.query(model_class).filter_by(org_id=org_id, host_id=host.id).first()

        assert app_data is not None
        # Verify at least one field was updated
        for field_name in fields_to_verify.keys():
            actual_value = getattr(app_data, field_name)
            original_value = sample_data[field_name]
            if isinstance(original_value, int):
                assert actual_value == original_value + 5
            elif isinstance(original_value, str) and field_name not in ["last_scan", "last_status"]:
                assert actual_value == f"updated_{original_value}"

    @pytest.mark.parametrize("app_name,model_class,sample_data,fields_to_verify", APPLICATION_TEST_DATA)
    def test_batch_processing(
        self, host_app_consumer, db_create_host, app_name, model_class, sample_data, fields_to_verify
    ):
        """Test processing multiple hosts in a single message for all application types."""
        host1 = db_create_host()
        host2 = db_create_host(extra_data={"org_id": host1.org_id})
        org_id = host1.org_id

        # Create data for second host (slightly different values)
        data2 = sample_data.copy()
        for key, value in data2.items():
            if isinstance(value, int):
                data2[key] = max(1, value - 2)  # Different value, but keep positive

        message = {
            "org_id": org_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "hosts": [
                {"id": str(host1.id), "data": sample_data},
                {"id": str(host2.id), "data": data2},
            ],
        }

        headers = [("application", app_name.encode("utf-8")), ("request_id", generate_uuid().encode("utf-8"))]
        host_app_consumer.handle_message(json.dumps(message), headers=headers)

        # Verify both records were created
        app_data1 = db.session.query(model_class).filter_by(org_id=org_id, host_id=host1.id).first()
        app_data2 = db.session.query(model_class).filter_by(org_id=org_id, host_id=host2.id).first()

        assert app_data1 is not None
        assert app_data2 is not None
        # Verify first host has original data
        first_field = list(fields_to_verify.keys())[0]
        assert getattr(app_data1, first_field) == sample_data[first_field]
        # Verify second host has different data (for numeric fields)
        if isinstance(sample_data[first_field], int):
            assert getattr(app_data2, first_field) == data2[first_field]


class TestHostAppMessageConsumerMetrics:
    """Test that metrics are properly recorded."""

    @patch("app.queue.host_mq.metrics")
    def test_metrics_on_success(self, mock_metrics, host_app_consumer, db_create_host):
        """Test that success metrics are incremented."""
        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        advisor_data = {"recommendations": 5, "incidents": 2, "critical": 3, "important": 2, "moderate": 0, "low": 0}
        message = create_host_app_message(org_id=org_id, host_id=host_id, data=advisor_data)

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        host_app_consumer.handle_message(json.dumps(message), headers=headers)

        mock_metrics.host_app_data_processing_success.labels.assert_not_called()
        # A handler return is not commit evidence; _run_batch records success after commit.

    @patch("app.queue.host_mq.metrics")
    def test_unicode_error_increments_failure_metric(self, mock_metrics, host_app_consumer):
        """Test that a unicode error increments host_app_data_failure"""
        valid_message = create_host_app_message(org_id="test-org", host_id=generate_uuid(), data={})
        raw = json.dumps(valid_message)
        # Inject an invalid surrogate pair that will fail in _sanitize_json_object_for_postgres
        raw = raw.replace("test-org", "test-org-\ud800")

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        with pytest.raises(InputFormatException, match="Invalid Unicode"):
            host_app_consumer.handle_message(raw, headers=headers)

        mock_metrics.host_app_data_failure.labels.assert_called_with(application="advisor", reason="invalid")

    @patch("app.queue.host_mq.metrics")
    def test_schema_validation_error_increments_failure_metric(self, mock_metrics, host_app_consumer):
        """Test that schema validation errors increment host_app_data_failure"""
        message = {}  # Missing required fields

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        with pytest.raises(ValidationError):
            host_app_consumer.handle_message(json.dumps(message), headers=headers)

        mock_metrics.host_app_data_failure.labels.assert_called_with(application="advisor", reason="invalid")
        mock_metrics.host_app_data_failure.labels.return_value.inc.assert_called_once()

    @patch("app.queue.host_mq.metrics")
    def test_unknown_application_increments_failure_metric(self, mock_metrics, host_app_consumer):
        """Test that an unknown application header increments host_app_data_failure."""
        message = create_host_app_message(org_id="test-org-id", host_id=generate_uuid(), data={})

        headers = [("application", b"unknown_app"), ("request_id", generate_uuid().encode("utf-8"))]
        with pytest.raises(ValidationException):
            host_app_consumer.handle_message(json.dumps(message), headers=headers)

        mock_metrics.host_app_data_failure.labels.assert_called_with(
            application="unknown_app", reason="unknown_application"
        )

    @patch("app.queue.host_mq.metrics")
    def test_missing_application_header_increments_failure_metric(self, mock_metrics, host_app_consumer):
        """Test that a missing application header increments host_app_data_failure."""
        message = {
            "org_id": "test-org-id",
            "timestamp": datetime.now(UTC).isoformat(),
            "hosts": [],
        }

        with pytest.raises(ValidationException):
            host_app_consumer.handle_message(json.dumps(message), headers=[])

        mock_metrics.host_app_data_failure.labels.assert_called_with(
            application="unknown", reason="missing_application_header"
        )


class TestHostAppMessageConsumerEdgeCases:
    """Test edge cases and error handling."""

    def test_empty_hosts_list(self, host_app_consumer):
        """Test handling of message with empty hosts list."""
        message = {
            "org_id": "test-org-id",
            "timestamp": datetime.now(UTC).isoformat(),
            "hosts": [],
        }

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        result = host_app_consumer.handle_message(json.dumps(message), headers=headers)

        assert result is not None

    @patch("app.queue.host_mq.db.session.execute")
    @patch("app.queue.host_mq.metrics")
    def test_database_error_handling(self, mock_metrics, mock_execute, host_app_consumer, db_create_host):
        """Test that database errors are properly handled and metrics are recorded."""
        from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError

        mock_execute.side_effect = SQLAlchemyOperationalError("Database connection failed", None, None)

        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        advisor_data = {"recommendations": 5, "incidents": 2, "critical": 3, "important": 2, "moderate": 0, "low": 0}
        message = create_host_app_message(org_id=org_id, host_id=host_id, data=advisor_data)

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        with pytest.raises(SQLAlchemyOperationalError, match="Database connection failed"):
            host_app_consumer.handle_message(json.dumps(message), headers=headers)

        mock_metrics.host_app_data_failure.labels.assert_called_with(
            application="advisor", reason="db_operational_error"
        )

    def test_foreign_key_violation_for_deleted_host(self, host_app_consumer, db_create_host):
        """FK violation when host was deleted between ingestion and app-data upsert is handled gracefully.

        Valid hosts in the same batch must still be upserted.
        """
        host = db_create_host()
        org_id = host.org_id
        nonexistent_host_id = generate_uuid()

        advisor_data = {"recommendations": 5, "incidents": 2, "critical": 3, "important": 2, "moderate": 0, "low": 0}
        message = {
            "org_id": org_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "hosts": [
                {"id": str(host.id), "data": advisor_data},
                {"id": nonexistent_host_id, "data": advisor_data},
            ],
        }

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        result = host_app_consumer.handle_message(json.dumps(message), headers=headers)
        assert [str(host_id) for host_id in result.persisted_host_ids] == [str(host.id)]

        app_data = db.session.query(HostAppDataAdvisor).filter_by(org_id=org_id, host_id=host.id).first()
        assert app_data is not None
        assert app_data.recommendations == 5

    def test_null_values_in_data(self, host_app_consumer, db_create_host):
        """Test handling of null values in application data."""
        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        # Advisor data with null values
        advisor_data = {
            "recommendations": None,
            "incidents": None,
            "critical": None,
            "important": None,
            "moderate": None,
            "low": None,
        }
        message = create_host_app_message(org_id=org_id, host_id=host_id, data=advisor_data)

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        host_app_consumer.handle_message(json.dumps(message), headers=headers)

        app_data = db.session.query(HostAppDataAdvisor).filter_by(org_id=org_id, host_id=host.id).first()

        assert app_data is not None
        assert app_data.recommendations is None
        assert app_data.incidents is None
        assert app_data.critical is None
        assert app_data.important is None
        assert app_data.moderate is None
        assert app_data.low is None


class TestHostAppDataValidation:
    """Test application-specific data validation according to host_app_events.spec.yaml."""

    def test_advisor_data_valid(self, host_app_consumer, db_create_host):
        """Test that valid Advisor data is accepted."""
        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        advisor_data = {"recommendations": 5, "incidents": 2, "critical": 3, "important": 2, "moderate": 0, "low": 0}
        message = create_host_app_message(org_id=org_id, host_id=host_id, data=advisor_data)

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        host_app_consumer.handle_message(json.dumps(message), headers=headers)

        app_data = db.session.query(HostAppDataAdvisor).filter_by(org_id=org_id, host_id=host.id).first()
        assert app_data is not None
        assert app_data.recommendations == 5
        assert app_data.incidents == 2
        assert app_data.critical == 3
        assert app_data.important == 2
        assert app_data.moderate == 0
        assert app_data.low == 0

    def test_advisor_data_invalid_type(self, host_app_consumer, db_create_host):
        """Test that Advisor data with wrong types is rejected."""
        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        # recommendations should be int, not string
        advisor_data = {
            "recommendations": "not_a_number",
            "incidents": 2,
            "critical": 3,
            "important": 2,
            "moderate": 0,
            "low": 0,
        }
        message = create_host_app_message(org_id=org_id, host_id=host_id, data=advisor_data)

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        with patch("app.queue.host_mq.metrics.host_app_data_failure") as mock_metric:
            host_app_consumer.handle_message(json.dumps(message), headers=headers)

            mock_metric.labels.assert_called_with(application="advisor", reason="invalid_host_data")
            mock_metric.labels.return_value.inc.assert_called_once()

        # Should not have been inserted into database
        app_data = db.session.query(HostAppDataAdvisor).filter_by(org_id=org_id, host_id=host.id).first()
        assert app_data is None

    def test_vulnerability_data_valid(self, host_app_consumer, db_create_host):
        """Test that valid Vulnerability data is accepted."""
        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        vuln_data = {
            "total_cves": 50,
            "critical_cves": 5,
            "important_cves": 10,
            "moderate_cves": 20,
            "low_cves": 15,
            "cves_with_security_rules": 8,
            "cves_with_known_exploits": 3,
        }
        message = create_host_app_message(org_id=org_id, host_id=host_id, data=vuln_data)

        headers = [("application", b"vulnerability"), ("request_id", generate_uuid().encode("utf-8"))]
        host_app_consumer.handle_message(json.dumps(message), headers=headers)

        app_data = db.session.query(HostAppDataVulnerability).filter_by(org_id=org_id, host_id=host.id).first()
        assert app_data is not None
        assert app_data.total_cves == 50
        assert app_data.critical_cves == 5
        assert app_data.moderate_cves == 20
        assert app_data.low_cves == 15

    def test_patch_data_maxlength_validation(self, host_app_consumer, db_create_host):
        """Test that Patch data exceeding maxLength is rejected."""
        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        # template_name should be max 255 chars
        patch_data = {"advisories_rhsa_installable": 10, "template_name": "x" * 300}
        message = create_host_app_message(org_id=org_id, host_id=host_id, data=patch_data)

        headers = [("application", b"patch"), ("request_id", generate_uuid().encode("utf-8"))]
        with patch("app.queue.host_mq.metrics.host_app_data_failure") as mock_metric:
            host_app_consumer.handle_message(json.dumps(message), headers=headers)

            mock_metric.labels.assert_called_with(application="patch", reason="invalid_host_data")
            mock_metric.labels.return_value.inc.assert_called_once()

        app_data = db.session.query(HostAppDataPatch).filter_by(org_id=org_id, host_id=host.id).first()
        assert app_data is None

    def test_compliance_data_datetime_valid(self, host_app_consumer, db_create_host):
        """Test that Compliance data with valid datetime is accepted."""
        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        compliance_data = {
            "policies": [{"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "name": "Policy 1"}],
            "last_scan": "2025-01-10T12:00:00Z",
        }
        message = create_host_app_message(org_id=org_id, host_id=host_id, data=compliance_data)

        headers = [("application", b"compliance"), ("request_id", generate_uuid().encode("utf-8"))]
        host_app_consumer.handle_message(json.dumps(message), headers=headers)

        app_data = db.session.query(HostAppDataCompliance).filter_by(org_id=org_id, host_id=host.id).first()
        assert app_data is not None
        assert app_data.policies[0]["id"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        assert app_data.policies[0]["name"] == "Policy 1"
        assert app_data.last_scan is not None

    def test_multiple_hosts_partial_validation_failure(self, host_app_consumer, db_create_host):
        """Test that when one host has invalid data, others are still processed."""
        host1 = db_create_host()
        org_id = host1.org_id
        host2 = db_create_host(extra_data={"org_id": org_id})
        host3 = db_create_host(extra_data={"org_id": org_id})

        # Create message with 3 hosts: 1 invalid, 2 valid
        message = {
            "org_id": org_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "hosts": [
                {
                    "id": str(host1.id),
                    "data": {
                        "recommendations": 5,
                        "incidents": 2,
                        "critical": 3,
                        "important": 2,
                        "moderate": 0,
                        "low": 0,
                    },
                },  # Valid
                {
                    "id": str(host2.id),
                    "data": {
                        "recommendations": "invalid",
                        "incidents": 1,
                        "critical": 3,
                        "important": 2,
                        "moderate": 0,
                        "low": 0,
                    },
                },  # Invalid
                {
                    "id": str(host3.id),
                    "data": {
                        "recommendations": 10,
                        "incidents": 3,
                        "critical": 4,
                        "important": 3,
                        "moderate": 2,
                        "low": 1,
                    },
                },  # Valid
            ],
        }

        headers = [("application", b"advisor"), ("request_id", generate_uuid().encode("utf-8"))]
        with patch("app.queue.host_mq.metrics.host_app_data_failure") as mock_metric:
            host_app_consumer.handle_message(json.dumps(message), headers=headers)

            # Should have incremented failure metric once (for host2)
            mock_metric.labels.assert_called_with(application="advisor", reason="invalid_host_data")
            mock_metric.labels.return_value.inc.assert_called_once()

        # host1 and host3 should be in database
        app_data1 = db.session.query(HostAppDataAdvisor).filter_by(org_id=org_id, host_id=host1.id).first()
        assert app_data1 is not None
        assert app_data1.recommendations == 5

        # host2 should not be in database
        app_data2 = db.session.query(HostAppDataAdvisor).filter_by(org_id=org_id, host_id=host2.id).first()
        assert app_data2 is None

        # host3 should be in database
        app_data3 = db.session.query(HostAppDataAdvisor).filter_by(org_id=org_id, host_id=host3.id).first()
        assert app_data3 is not None
        assert app_data3.recommendations == 10


class TestHostAppMessageConsumerUnknownFields:
    """Verify that unknown fields in Kafka messages are silently ignored.

    Downstream apps may deploy new fields before HBI adds matching columns.
    The schemas must use EXCLUDE so ingestion continues without errors.
    """

    @pytest.mark.parametrize("app_name,model_class,sample_data,fields_to_verify", APPLICATION_TEST_DATA)
    def test_unknown_fields_are_ignored(
        self, host_app_consumer, db_create_host, app_name, model_class, sample_data, fields_to_verify
    ):
        """Messages with extra/unknown fields must be accepted; only known fields are persisted."""
        host = db_create_host()
        org_id = host.org_id
        host_id = str(host.id)

        data_with_extra_fields = {
            **sample_data,
            "completely_unknown_field": 42,
            "another_future_field": "some_value",
        }

        message = create_host_app_message(org_id=org_id, host_id=host_id, data=data_with_extra_fields)
        headers = [("application", app_name.encode("utf-8")), ("request_id", generate_uuid().encode("utf-8"))]
        host_app_consumer.handle_message(json.dumps(message), headers=headers)

        app_data = db.session.query(model_class).filter_by(org_id=org_id, host_id=host.id).first()
        assert app_data is not None
        for field_name, expected_value in fields_to_verify.items():
            assert getattr(app_data, field_name) == expected_value
        assert not hasattr(app_data, "completely_unknown_field")
        assert not hasattr(app_data, "another_future_field")
