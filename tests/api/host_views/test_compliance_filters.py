from __future__ import annotations

from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from tests.helpers.api_utils import assert_response_status
from tests.helpers.api_utils import build_host_view_url
from tests.helpers.api_utils import create_mock_rbac_response
from tests.helpers.db_utils import db_create_host_app_data

_POLICY = {"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "name": "PCI DSS"}


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _compliance_hosts(db_create_host):
    """Seed the Compliance rows these filters can distinguish.

    Compliance publishes policies as a list. assigned is at least one item.
    not_assigned is exactly []. A host with no compliance row matches neither.
    """
    now = datetime.now(UTC)
    rows = {
        "assigned_recent": {"policies": [_POLICY], "last_scan": now - timedelta(hours=2)},
        "assigned_old": {"policies": [_POLICY], "last_scan": now - timedelta(days=40)},
        "not_assigned_recent": {"policies": [], "last_scan": now - timedelta(hours=2)},
        "not_assigned_mid": {"policies": [], "last_scan": now - timedelta(days=10)},
        "assigned_no_scan": {"policies": [_POLICY], "last_scan": None},
    }
    hosts = {}
    for name, data in rows.items():
        host = db_create_host(extra_data={"display_name": name})
        db_create_host_app_data(host.id, host.org_id, "compliance", **data)
        hosts[name] = host
    hosts["never_sent"] = db_create_host(extra_data={"display_name": "never_sent"})
    return hosts, now


def _assert_compliance_filter(api_get, hosts, query, expected):
    response_status, response_data = api_get(build_host_view_url(query=query))
    assert_response_status(response_status, 200)
    result_ids = {str(row["id"]) for row in response_data["results"]}
    expected_ids = {str(hosts[name].id) for name in expected}
    assert result_ids == expected_ids
    assert response_data["total"] == len(expected)


class TestPolicyAssignmentFilter:
    """policy_assignment is a repeated query param. Values are OR."""

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("?policy_assignment=assigned", {"assigned_recent", "assigned_old", "assigned_no_scan"}),
            ("?policy_assignment=not_assigned", {"not_assigned_recent", "not_assigned_mid"}),
            (
                "?policy_assignment=assigned&policy_assignment=not_assigned",
                {
                    "assigned_recent",
                    "assigned_old",
                    "assigned_no_scan",
                    "not_assigned_recent",
                    "not_assigned_mid",
                },
            ),
        ],
    )
    def test_policy_assignment_combinations(self, api_get, db_create_host, query, expected):
        hosts, _now = _compliance_hosts(db_create_host)
        _assert_compliance_filter(api_get, hosts, query, expected)

    @pytest.mark.parametrize(
        "query",
        [
            "?policy_assignment=maybe",
            "?policy_assignment=present",
            "?policy_assignment=assigned,not_assigned",
        ],
    )
    def test_invalid_policy_assignment_returns_400(self, api_get, query):
        response_status, _ = api_get(build_host_view_url(query=query))
        assert_response_status(response_status, 400)

    def test_host_with_no_compliance_row_matches_neither(self, api_get, db_create_host):
        hosts, _now = _compliance_hosts(db_create_host)
        never_sent = str(hosts["never_sent"].id)
        for value in ("assigned", "not_assigned"):
            _status, data = api_get(build_host_view_url(query=f"?policy_assignment={value}"))
            ids = {str(row["id"]) for row in data["results"]}
            assert never_sent not in ids


class TestComplianceLastScanTimeFilter:
    """compliance_last_scan_start and compliance_last_scan_end bound last_scan."""

    def test_within_the_last_day(self, api_get, db_create_host):
        hosts, now = _compliance_hosts(db_create_host)
        start = _iso(now - timedelta(hours=24))
        _assert_compliance_filter(
            api_get,
            hosts,
            f"?compliance_last_scan_start={start}",
            {"assigned_recent", "not_assigned_recent"},
        )

    def test_more_than_30_days_ago(self, api_get, db_create_host):
        hosts, now = _compliance_hosts(db_create_host)
        end = _iso(now - timedelta(days=30))
        _assert_compliance_filter(api_get, hosts, f"?compliance_last_scan_end={end}", {"assigned_old"})

    def test_custom_range(self, api_get, db_create_host):
        hosts, now = _compliance_hosts(db_create_host)
        start = _iso(now - timedelta(days=12))
        end = _iso(now - timedelta(days=8))
        _assert_compliance_filter(
            api_get,
            hosts,
            f"?compliance_last_scan_start={start}&compliance_last_scan_end={end}",
            {"not_assigned_mid"},
        )

    @pytest.mark.parametrize(
        "query",
        [
            "?compliance_last_scan_start=not-a-date",
            "?compliance_last_scan_end=not-a-date",
            "?compliance_last_scan_start=2026-02-01T00:00:00Z&compliance_last_scan_end=2026-01-01T00:00:00Z",
            "?compliance_last_scan_start=2026-01-01T00:00:00Z&compliance_last_scan_start=2026-01-02T00:00:00Z",
            "?compliance_last_scan_end=2026-01-01T00:00:00Z&compliance_last_scan_end=2026-01-02T00:00:00Z",
        ],
    )
    def test_invalid_compliance_last_scan_time_returns_400(self, api_get, query):
        response_status, _ = api_get(build_host_view_url(query=query))
        assert_response_status(response_status, 400)


class TestCombinedComplianceFilters:
    """The assignment and the time bounds are AND."""

    def test_assigned_within_the_last_day(self, api_get, db_create_host):
        hosts, now = _compliance_hosts(db_create_host)
        start = _iso(now - timedelta(hours=24))
        _assert_compliance_filter(
            api_get,
            hosts,
            f"?policy_assignment=assigned&compliance_last_scan_start={start}",
            {"assigned_recent"},
        )

    def test_not_assigned_more_than_30_days_ago_is_empty(self, api_get, db_create_host):
        hosts, now = _compliance_hosts(db_create_host)
        end = _iso(now - timedelta(days=30))
        _assert_compliance_filter(
            api_get,
            hosts,
            f"?policy_assignment=not_assigned&compliance_last_scan_end={end}",
            set(),
        )

    def test_assigned_with_no_scan_matches_no_time_bound(self, api_get, db_create_host):
        hosts, now = _compliance_hosts(db_create_host)
        start = _iso(now - timedelta(hours=24))
        _status, data = api_get(
            build_host_view_url(query=f"?policy_assignment=assigned&compliance_last_scan_start={start}")
        )
        ids = {str(row["id"]) for row in data["results"]}
        assert str(hosts["assigned_no_scan"].id) not in ids


@pytest.mark.usefixtures("enable_rbac")
class TestComplianceFilterRBAC:
    """Compliance filters require the compliance system read permission."""

    def _mock_rbac(self, mocker, response_file):
        mock_data = create_mock_rbac_response(response_file)
        mocker.patch("lib.middleware.get_rbac_permissions", return_value=mock_data)
        mocker.patch("lib.middleware.get_flag_value", return_value=True)

    @pytest.mark.parametrize(
        "query",
        [
            "?policy_assignment=assigned",
            "?policy_assignment=not_assigned",
            "?compliance_last_scan_start=2026-01-01T00:00:00Z",
            "?compliance_last_scan_end=2026-01-01T00:00:00Z",
        ],
    )
    def test_compliance_filters_denied_without_permission(self, api_get, mocker, query):
        self._mock_rbac(mocker, "tests/helpers/rbac-mock-data/inv-hosts-read-advisor-only.json")
        response_status, _ = api_get(build_host_view_url(query=query))
        assert_response_status(response_status, 403)

    def test_compliance_filters_allowed_with_permission(self, api_get, db_create_host, mocker):
        db_create_host()
        self._mock_rbac(mocker, "tests/helpers/rbac-mock-data/inv-hosts-read-all-apps.json")
        response_status, _ = api_get(build_host_view_url(query="?policy_assignment=assigned"))
        assert_response_status(response_status, 200)
