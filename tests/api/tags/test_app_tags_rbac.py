import pytest

from app.models import Host
from app.models import db
from tests.helpers.api_utils import HOST_WRITE_ALLOWED_RBAC_RESPONSE_FILES
from tests.helpers.api_utils import HOST_WRITE_PROHIBITED_RBAC_RESPONSE_FILES
from tests.helpers.api_utils import create_custom_rbac_response
from tests.helpers.api_utils import create_mock_rbac_response


def _bulk_tag_payload(host_ids, tags=None):
    return {
        "tags": tags or [{"namespace": "test", "key": "env", "value": "prod"}],
        "host_id_list": host_ids,
    }


@pytest.mark.usefixtures("enable_rbac")
def test_bulk_tag_hosts_rbac_allowed(subtests, mocker, api_post, db_create_host):
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")

    for response_file in HOST_WRITE_ALLOWED_RBAC_RESPONSE_FILES:
        mock_rbac_response = create_mock_rbac_response(response_file)
        with subtests.test():
            get_rbac_permissions_mock.return_value = mock_rbac_response
            host = db_create_host(extra_data={"tags": {}})

            status_code, data = api_post("/tags", host_data=_bulk_tag_payload([str(host.id)]))
            assert status_code == 200
            assert data["processed_hosts"] == 1


@pytest.mark.usefixtures("enable_rbac")
def test_bulk_tag_hosts_rbac_denied(subtests, mocker, api_post, db_create_host):
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")

    for response_file in HOST_WRITE_PROHIBITED_RBAC_RESPONSE_FILES:
        mock_rbac_response = create_mock_rbac_response(response_file)
        with subtests.test():
            get_rbac_permissions_mock.return_value = mock_rbac_response
            host = db_create_host(extra_data={"tags": {}})

            status_code, _ = api_post("/tags", host_data=_bulk_tag_payload([str(host.id)]))
            assert status_code == 403

            refreshed = db.session.query(Host).filter(Host.id == host.id).one()
            assert refreshed.tags == {}


@pytest.mark.usefixtures("enable_rbac")
def test_bulk_tag_hosts_rbac_workspace_filters_hosts(
    mocker, api_post, db_create_host, db_create_group, db_create_host_group_assoc
):
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")

    group = db_create_group("allowed-group")
    allowed_host = db_create_host(extra_data={"tags": {}})
    allowed_host_id = str(allowed_host.id)
    db_create_host_group_assoc(allowed_host.id, group.id)

    denied_host = db_create_host(extra_data={"tags": {}})
    denied_host_id = str(denied_host.id)

    get_rbac_permissions_mock.return_value = create_custom_rbac_response([str(group.id)], hosts_permission="write")

    payload = _bulk_tag_payload([allowed_host_id, denied_host_id])
    status_code, data = api_post("/tags", host_data=payload)

    assert status_code == 200
    assert data["processed_hosts"] == 1
    assert denied_host_id in data["not_found_hosts"]

    allowed_refreshed = db.session.query(Host).filter(Host.id == allowed_host_id).one()
    assert "test" in allowed_refreshed.tags

    denied_refreshed = db.session.query(Host).filter(Host.id == denied_host_id).one()
    assert denied_refreshed.tags == {}


@pytest.mark.usefixtures("enable_rbac")
def test_bulk_tag_hosts_rbac_allowed_ungrouped(mocker, api_post, db_create_host, db_create_group):
    get_rbac_permissions_mock = mocker.patch("lib.middleware.get_rbac_permissions")

    db_create_group("ungrouped-hosts", ungrouped=True)

    get_rbac_permissions_mock.return_value = create_custom_rbac_response([None], hosts_permission="write")

    host = db_create_host(extra_data={"tags": {}})

    status_code, data = api_post("/tags", host_data=_bulk_tag_payload([str(host.id)]))
    assert status_code == 200
    assert data["processed_hosts"] == 1


def test_bulk_tag_hosts_read_only_mode(inventory_config, mocker, api_post, db_create_host):
    inventory_config.bypass_rbac = True
    mocker.patch("lib.feature_flags.get_flag_value", return_value=True)

    host = db_create_host(extra_data={"tags": {}})

    status_code, _ = api_post("/tags", host_data=_bulk_tag_payload([str(host.id)]))
    assert status_code == 503

    refreshed = db.session.query(Host).filter(Host.id == host.id).one()
    assert refreshed.tags == {}
