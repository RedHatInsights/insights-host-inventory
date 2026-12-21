import json
from collections.abc import Iterator
from time import monotonic
from time import sleep
from typing import Any

from requests import Response
from requests.exceptions import HTTPError
from requests.exceptions import JSONDecodeError

from integration_tests.utils.user import TestUser

MAX_PAGE_SIZE = 100


def _non_null_params(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


def _has_filter_value(value: object) -> bool:
    if isinstance(value, dict):
        return any(_has_filter_value(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_filter_value(item) for item in value)
    return True


def _iter_org_ids(data: object) -> Iterator[object]:
    if isinstance(data, dict):
        for key, value in data.items():
            if key == "org_id":
                yield value
            yield from _iter_org_ids(value)
    elif isinstance(data, list):
        for item in data:
            yield from _iter_org_ids(item)


class InventoryAPI:
    def __init__(self, test_user: TestUser) -> None:
        self._test_user = test_user
        self.session = test_user.api_session
        self.base_url = f"{test_user.base_url}{test_user.config.hbi_api_base_path}"

    def _request(self, method: str, path: str, **kwargs: Any) -> Response:
        response = self.session.request(method, f"{self.base_url}{path}", **kwargs)
        try:
            data = response.json()
        except JSONDecodeError:
            return response

        org_ids = list(_iter_org_ids(data))
        if not org_ids:
            return response

        expected_org_id = self._test_user.org_id
        for org_id in org_ids:
            if org_id != expected_org_id:
                raise AssertionError(
                    f"CRITICAL DATA LEAK! {response.url} returned org_id {org_id!r}; expected {expected_org_id!r}"
                )
        return response

    def get_host_list_response(
        self,
        *,
        display_name: str | None = None,
        fqdn: str | None = None,
        hostname_or_id: str | None = None,
        insights_id: str | None = None,
        subscription_manager_id: str | None = None,
        provider_id: str | None = None,
        provider_type: str | None = None,
        updated_start: str | None = None,
        updated_end: str | None = None,
        last_check_in_start: str | None = None,
        last_check_in_end: str | None = None,
        group_name: list[str] | None = None,
        workspace_name: list[str] | None = None,
        group_id: list[str] | None = None,
        branch_id: str | None = None,
        per_page: int | None = None,
        page: int | None = None,
        order_by: str | None = None,
        order_how: str | None = None,
        staleness: list[str] | None = None,
        tags: list[str] | None = None,
        registered_with: list[str] | None = None,
        system_type: list[str] | None = None,
        filter: dict[str, Any] | None = None,
        fields: dict[str, Any] | None = None,
    ) -> Response:
        """Send a GET request to /hosts and return the raw response.

        All parameters are optional and correspond to the query parameters
        defined in the HBI API specification.  Parameters set to None are
        omitted from the request.
        """
        params = _non_null_params(
            display_name=display_name,
            fqdn=fqdn,
            hostname_or_id=hostname_or_id,
            insights_id=insights_id,
            subscription_manager_id=subscription_manager_id,
            provider_id=provider_id,
            provider_type=provider_type,
            updated_start=updated_start,
            updated_end=updated_end,
            last_check_in_start=last_check_in_start,
            last_check_in_end=last_check_in_end,
            group_name=group_name,
            workspace_name=workspace_name,
            group_id=group_id,
            branch_id=branch_id,
            per_page=per_page,
            page=page,
            order_by=order_by,
            order_how=order_how,
            staleness=staleness,
            tags=tags,
            registered_with=registered_with,
            system_type=system_type,
            filter=filter,
            fields=fields,
        )
        return self._request("GET", "/hosts", params=params)

    def get_host_list(
        self,
        *,
        display_name: str | None = None,
        fqdn: str | None = None,
        hostname_or_id: str | None = None,
        insights_id: str | None = None,
        subscription_manager_id: str | None = None,
        provider_id: str | None = None,
        provider_type: str | None = None,
        updated_start: str | None = None,
        updated_end: str | None = None,
        last_check_in_start: str | None = None,
        last_check_in_end: str | None = None,
        group_name: list[str] | None = None,
        workspace_name: list[str] | None = None,
        group_id: list[str] | None = None,
        branch_id: str | None = None,
        per_page: int | None = None,
        page: int | None = None,
        order_by: str | None = None,
        order_how: str | None = None,
        staleness: list[str] | None = None,
        tags: list[str] | None = None,
        registered_with: list[str] | None = None,
        system_type: list[str] | None = None,
        filter: dict[str, Any] | None = None,
        fields: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Send a GET request to /hosts and return the parsed JSON body.

        Raises requests.HTTPError if the response status code indicates
        a failure.  All parameters are forwarded to get_host_list_response.
        """
        response = self.get_host_list_response(
            display_name=display_name,
            fqdn=fqdn,
            hostname_or_id=hostname_or_id,
            insights_id=insights_id,
            subscription_manager_id=subscription_manager_id,
            provider_id=provider_id,
            provider_type=provider_type,
            updated_start=updated_start,
            updated_end=updated_end,
            last_check_in_start=last_check_in_start,
            last_check_in_end=last_check_in_end,
            group_name=group_name,
            workspace_name=workspace_name,
            group_id=group_id,
            branch_id=branch_id,
            per_page=per_page,
            page=page,
            order_by=order_by,
            order_how=order_how,
            staleness=staleness,
            tags=tags,
            registered_with=registered_with,
            system_type=system_type,
            filter=filter,
            fields=fields,
        )
        response.raise_for_status()

        response_json = response.json()
        return response_json["results"]

    def get_hosts_by_id_response(
        self,
        host_id_list: list[str],
        *,
        branch_id: str | None = None,
        per_page: int | None = None,
        page: int | None = None,
        order_by: str | None = None,
        order_how: str | None = None,
        fields: dict[str, Any] | None = None,
    ) -> Response:
        """Send a GET request to /hosts/{host_id_list} and return the raw response.

        Args:
            host_id_list: One or more host IDs to look up.
        """
        host_ids = ",".join(host_id_list)
        params = _non_null_params(
            branch_id=branch_id,
            per_page=per_page,
            page=page,
            order_by=order_by,
            order_how=order_how,
            fields=fields,
        )
        return self._request("GET", f"/hosts/{host_ids}", params=params)

    def get_hosts_by_id(
        self,
        host_id_list: list[str],
        *,
        branch_id: str | None = None,
        per_page: int | None = None,
        page: int | None = None,
        order_by: str | None = None,
        order_how: str | None = None,
        fields: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Send a GET request to /hosts/{host_id_list} and return the parsed JSON body.

        Raises requests.HTTPError if the response status code indicates
        a failure.  All parameters are forwarded to get_hosts_by_id_response.

        Args:
            host_id_list: One or more host IDs to look up.
        """
        response = self.get_hosts_by_id_response(
            host_id_list,
            branch_id=branch_id,
            per_page=per_page,
            page=page,
            order_by=order_by,
            order_how=order_how,
            fields=fields,
        )
        response.raise_for_status()

        response_json = response.json()
        return response_json["results"]

    def get_hosts_system_profile_response(
        self,
        host_id_list: list[str],
        *,
        branch_id: str | None = None,
        per_page: int | None = None,
        page: int | None = None,
        order_by: str | None = None,
        order_how: str | None = None,
        fields: dict[str, list[str]] | None = None,
    ) -> Response:
        """Send a GET request to /hosts/{host_id_list}/system_profile and return the raw response."""
        host_ids = ",".join(host_id_list)
        params = _non_null_params(
            branch_id=branch_id,
            per_page=per_page,
            page=page,
            order_by=order_by,
            order_how=order_how,
        )
        params.update({f"fields[{name}]": ",".join(values) for name, values in (fields or {}).items()})
        return self._request("GET", f"/hosts/{host_ids}/system_profile", params=params)

    def get_hosts_system_profile(
        self,
        host_id_list: list[str],
        *,
        branch_id: str | None = None,
        per_page: int | None = None,
        page: int | None = None,
        order_by: str | None = None,
        order_how: str | None = None,
        fields: dict[str, list[str]] | None = None,
    ) -> list[dict[str, Any]]:
        """Get the system profiles for the specified hosts, raising requests.HTTPError on failure."""
        response = self.get_hosts_system_profile_response(
            host_id_list,
            branch_id=branch_id,
            per_page=per_page,
            page=page,
            order_by=order_by,
            order_how=order_how,
            fields=fields,
        )
        response.raise_for_status()
        return response.json()["results"]

    def delete_hosts_by_id_response(
        self,
        host_id_list: list[str],
        *,
        branch_id: str | None = None,
    ) -> Response:
        """Send a DELETE request to /hosts/{host_id_list} and return the raw response."""
        host_ids = ",".join(host_id_list)
        return self._request("DELETE", f"/hosts/{host_ids}", params=_non_null_params(branch_id=branch_id))

    def delete_hosts_by_id(
        self, host_id_list: list[str], *, branch_id: str | None = None, wait_for_deleted: bool = True
    ) -> None:
        """Delete the specified hosts and wait for them to disappear unless wait_for_deleted is False."""
        response = self.delete_hosts_by_id_response(host_id_list, branch_id=branch_id)
        response.raise_for_status()
        if not wait_for_deleted:
            return

        pending_ids = host_id_list
        for _ in range(20):
            remaining_ids = []
            for host_id in pending_ids:
                # A batch lookup returns 404 even when only one of the requested hosts is missing.
                response = self.get_hosts_by_id_response([host_id], branch_id=branch_id)
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                if response.json()["results"]:
                    remaining_ids.append(host_id)
            if not remaining_ids:
                return
            pending_ids = remaining_ids
            sleep(0.5)
        raise TimeoutError(f"Hosts were still visible after deletion: {', '.join(pending_ids)}")

    def delete_hosts_response(
        self,
        *,
        display_name: str | None = None,
        fqdn: str | None = None,
        hostname_or_id: str | None = None,
        insights_id: str | None = None,
        subscription_manager_id: str | None = None,
        provider_id: str | None = None,
        provider_type: str | None = None,
        updated_start: str | None = None,
        updated_end: str | None = None,
        last_check_in_start: str | None = None,
        last_check_in_end: str | None = None,
        group_name: list[str] | None = None,
        workspace_name: list[str] | None = None,
        group_id: list[str] | None = None,
        workspace_id: list[str] | None = None,
        staleness: list[str] | None = None,
        tags: list[str] | None = None,
        registered_with: list[str] | None = None,
        system_type: list[str] | None = None,
        filter: dict[str, Any] | None = None,
    ) -> Response:
        """Send a filtered DELETE request to /hosts and return the raw response.

        Parameters set to None are omitted. The API requires at least one filter.
        An empty structured filter raises ValueError before sending the request.
        """
        if filter is not None and not _has_filter_value(filter):
            raise ValueError("DELETE /hosts structured filter must contain at least one value.")

        params = _non_null_params(
            display_name=display_name,
            fqdn=fqdn,
            hostname_or_id=hostname_or_id,
            insights_id=insights_id,
            subscription_manager_id=subscription_manager_id,
            provider_id=provider_id,
            provider_type=provider_type,
            updated_start=updated_start,
            updated_end=updated_end,
            last_check_in_start=last_check_in_start,
            last_check_in_end=last_check_in_end,
            group_name=group_name,
            workspace_name=workspace_name,
            group_id=group_id,
            workspace_id=workspace_id,
            staleness=staleness,
            tags=tags,
            registered_with=registered_with,
            system_type=system_type,
        )
        params.update({f"filter[{name}]": json.dumps(value) for name, value in (filter or {}).items()})
        return self._request("DELETE", "/hosts", params=params)

    def delete_hosts(
        self,
        *,
        display_name: str | None = None,
        fqdn: str | None = None,
        hostname_or_id: str | None = None,
        insights_id: str | None = None,
        subscription_manager_id: str | None = None,
        provider_id: str | None = None,
        provider_type: str | None = None,
        updated_start: str | None = None,
        updated_end: str | None = None,
        last_check_in_start: str | None = None,
        last_check_in_end: str | None = None,
        group_name: list[str] | None = None,
        workspace_name: list[str] | None = None,
        group_id: list[str] | None = None,
        workspace_id: list[str] | None = None,
        staleness: list[str] | None = None,
        tags: list[str] | None = None,
        registered_with: list[str] | None = None,
        system_type: list[str] | None = None,
        filter: dict[str, Any] | None = None,
    ) -> dict[str, int]:
        """Delete matching hosts and return the hosts_found and hosts_deleted counts."""
        response = self.delete_hosts_response(
            display_name=display_name,
            fqdn=fqdn,
            hostname_or_id=hostname_or_id,
            insights_id=insights_id,
            subscription_manager_id=subscription_manager_id,
            provider_id=provider_id,
            provider_type=provider_type,
            updated_start=updated_start,
            updated_end=updated_end,
            last_check_in_start=last_check_in_start,
            last_check_in_end=last_check_in_end,
            group_name=group_name,
            workspace_name=workspace_name,
            group_id=group_id,
            workspace_id=workspace_id,
            staleness=staleness,
            tags=tags,
            registered_with=registered_with,
            system_type=system_type,
            filter=filter,
        )
        response.raise_for_status()
        return response.json()

    def get_default_staleness_response(self) -> Response:
        """Send a GET request to /account/staleness/defaults and return the raw response."""
        return self._request("GET", "/account/staleness/defaults")

    def get_default_staleness(self) -> dict[str, Any]:
        """Get the system default staleness settings, raising on failure."""
        response = self.get_default_staleness_response()
        response.raise_for_status()
        return response.json()

    def get_staleness_response(self) -> Response:
        """Send a GET request to /account/staleness and return the raw response."""
        return self._request("GET", "/account/staleness")

    def get_staleness(self) -> dict[str, Any]:
        """Get the account's effective staleness settings, raising on failure."""
        response = self.get_staleness_response()
        response.raise_for_status()
        return response.json()

    def create_staleness_response(self, body: dict[str, Any]) -> Response:
        """Send a POST request to /account/staleness and return the raw response."""
        return self._request("POST", "/account/staleness", json=body)

    def create_staleness(self, settings: dict[str, int]) -> dict[str, Any]:
        """Create custom staleness settings, raising on failure."""
        response = self.create_staleness_response(settings)
        response.raise_for_status()
        return response.json()

    def patch_staleness_response(self, body: dict[str, Any]) -> Response:
        """Send a PATCH request to /account/staleness and return the raw response."""
        return self._request("PATCH", "/account/staleness", json=body)

    def patch_staleness(self, settings: dict[str, int]) -> dict[str, Any]:
        """Update custom staleness settings, raising on failure."""
        response = self.patch_staleness_response(settings)
        response.raise_for_status()
        return response.json()

    def delete_staleness_response(self) -> Response:
        """Send a DELETE request to /account/staleness and return the raw response."""
        return self._request("DELETE", "/account/staleness")

    def delete_staleness(self, *, missing_ok: bool = False) -> None:
        """Delete the account's custom staleness settings, optionally tolerating a missing record."""
        response = self.delete_staleness_response()
        if not (missing_ok and response.status_code == 404):
            response.raise_for_status()

    def get_workspace_list_response(
        self,
        *,
        name: str | None = None,
        workspace_type: str | None = None,
        per_page: int | None = None,
        page: int | None = None,
        order_by: str | None = None,
        order_how: str | None = None,
    ) -> Response:
        """Send a GET request to /groups and return the raw response."""
        params = _non_null_params(
            name=name,
            group_type=workspace_type,
            per_page=per_page,
            page=page,
            order_by=order_by,
            order_how=order_how,
        )
        return self._request("GET", "/groups", params=params)

    def get_workspace_list(
        self,
        *,
        name: str | None = None,
        workspace_type: str | None = None,
        per_page: int | None = None,
        page: int | None = None,
        order_by: str | None = None,
        order_how: str | None = None,
    ) -> list[dict[str, Any]]:
        """Get the workspaces on the requested page, raising on failure."""
        response = self.get_workspace_list_response(
            name=name,
            workspace_type=workspace_type,
            per_page=per_page,
            page=page,
            order_by=order_by,
            order_how=order_how,
        )
        response.raise_for_status()
        return response.json()["results"]

    def get_all_workspaces(
        self, *, name: str | None = None, workspace_type: str | None = None
    ) -> list[dict[str, Any]]:
        """List workspaces matching the filters across all pages."""
        workspaces: list[dict[str, Any]] = []
        page = 1
        while True:
            response = self.get_workspace_list_response(
                name=name, workspace_type=workspace_type, per_page=MAX_PAGE_SIZE, page=page
            )
            response.raise_for_status()
            data = response.json()
            workspaces.extend(data["results"])
            if page * MAX_PAGE_SIZE >= data["total"]:
                return workspaces
            page += 1

    def get_workspaces_by_id_response(
        self,
        workspace_id_list: list[str],
        *,
        per_page: int | None = None,
        page: int | None = None,
        order_by: str | None = None,
        order_how: str | None = None,
    ) -> Response:
        """Send a GET request to /groups/{group_id_list} and return the raw response."""
        workspace_ids = ",".join(workspace_id_list)
        params = _non_null_params(per_page=per_page, page=page, order_by=order_by, order_how=order_how)
        return self._request("GET", f"/groups/{workspace_ids}", params=params)

    def get_workspaces_by_id(
        self,
        workspace_id_list: list[str],
        *,
        per_page: int | None = None,
        page: int | None = None,
        order_by: str | None = None,
        order_how: str | None = None,
    ) -> list[dict[str, Any]]:
        """Get a page of workspaces by ID, raising on failure."""
        response = self.get_workspaces_by_id_response(
            workspace_id_list, per_page=per_page, page=page, order_by=order_by, order_how=order_how
        )
        response.raise_for_status()
        return response.json()["results"]

    def create_workspace_response(self, body: dict[str, Any]) -> Response:
        """Send a POST request to /groups and return the raw response."""
        return self._request("POST", "/groups", json=body)

    def create_workspace(
        self, name: str, host_ids: list[str] | None = None, *, wait_for_created: bool = True
    ) -> dict[str, Any]:
        """Create a workspace and wait for its name and membership to be visible."""
        response = self.create_workspace_response(_non_null_params(name=name, host_ids=host_ids))
        response.raise_for_status()
        workspace = response.json()
        if wait_for_created:
            self.wait_for_workspace(workspace["id"], name.strip(), host_ids=host_ids or [])
        return workspace

    def patch_workspace_response(self, workspace_id: str, body: dict[str, Any]) -> Response:
        """Send a PATCH request to /groups/{group_id} and return the raw response."""
        return self._request("PATCH", f"/groups/{workspace_id}", json=body)

    def patch_workspace(
        self,
        workspace_id: str,
        *,
        name: str | None = None,
        host_ids: list[str] | None = None,
        wait_for_updated: bool = True,
    ) -> dict[str, Any]:
        """Patch a workspace and wait for its updated data to be visible."""
        response = self.patch_workspace_response(workspace_id, _non_null_params(name=name, host_ids=host_ids))
        response.raise_for_status()
        workspace = response.json()
        if wait_for_updated:
            expected_name = name.strip() if name is not None else workspace["name"]
            self.wait_for_workspace(workspace_id, expected_name, host_ids=host_ids, host_count=workspace["host_count"])
        return workspace

    def delete_workspaces_response(self, workspace_id_list: list[str]) -> Response:
        """Send a DELETE request to /groups/{group_id_list} and return the raw response."""
        workspace_ids = ",".join(workspace_id_list)
        return self._request("DELETE", f"/groups/{workspace_ids}")

    def delete_workspaces(self, workspace_id_list: list[str]) -> None:
        """Delete the specified workspaces, raising on failure."""
        self.delete_workspaces_response(workspace_id_list).raise_for_status()

    def add_hosts_to_workspace_response(self, workspace_id: str, body: list[str] | dict[str, str]) -> Response:
        """Send a POST request to /groups/{group_id}/hosts and return the raw response."""
        return self._request("POST", f"/groups/{workspace_id}/hosts", json=body)

    def add_hosts_to_workspace(
        self, workspace_id: str, host_id_list: list[str], *, wait_for_updated: bool = True
    ) -> dict[str, Any]:
        """Add hosts to a workspace and wait for its updated host count to be visible."""
        response = self.add_hosts_to_workspace_response(workspace_id, host_id_list)
        response.raise_for_status()
        workspace = response.json()
        if wait_for_updated:
            self.wait_for_workspace(workspace_id, workspace["name"], host_count=workspace["host_count"])
        return workspace

    def remove_hosts_from_workspace_response(self, workspace_id: str, host_id_list: list[str]) -> Response:
        """Send a DELETE request to /groups/{group_id}/hosts/{host_id_list} and return the raw response."""
        host_ids = ",".join(host_id_list)
        return self._request("DELETE", f"/groups/{workspace_id}/hosts/{host_ids}")

    def remove_hosts_from_workspace(self, workspace_id: str, host_id_list: list[str]) -> None:
        """Remove the specified hosts from a workspace, raising on failure."""
        self.remove_hosts_from_workspace_response(workspace_id, host_id_list).raise_for_status()

    def remove_hosts_from_workspaces_response(self, host_id_list: list[str]) -> Response:
        """Send a DELETE request to /groups/hosts/{host_id_list} and return the raw response."""
        host_ids = ",".join(host_id_list)
        return self._request("DELETE", f"/groups/hosts/{host_ids}")

    def remove_hosts_from_workspaces(self, host_id_list: list[str]) -> None:
        """Remove the specified hosts from their workspaces, raising on failure."""
        self.remove_hosts_from_workspaces_response(host_id_list).raise_for_status()

    def wait_for_workspace(
        self,
        workspace_id: str,
        name: str,
        *,
        host_ids: list[str] | None = None,
        host_count: int | None = None,
    ) -> None:
        """Wait for the workspace and its name-based host lookup to agree with the expected data."""
        expected_ids = set(host_ids) if host_ids is not None else None
        if expected_ids is not None:
            host_count = len(expected_ids)

        deadline = monotonic() + 30
        while True:
            response = self.get_workspaces_by_id_response([workspace_id])
            if response.status_code != 404:
                response.raise_for_status()
                (workspace,) = response.json()["results"]
                if (
                    workspace["id"] == workspace_id
                    and workspace["name"] == name
                    and (host_count is None or workspace["host_count"] == host_count)
                    and self._workspace_members_match(name, workspace["host_count"], expected_ids)
                ):
                    return
            if monotonic() >= deadline:
                raise TimeoutError(
                    f"Workspace {workspace_id} did not reach name={name!r}, host_count={host_count}, "
                    f"host_ids={host_ids!r}. Last workspace response: {response.text}"
                )
            sleep(0.5)

    def _workspace_members_match(self, name: str, host_count: int, expected_ids: set[str] | None) -> bool:
        actual_ids: set[str] = set()
        # Check one page beyond a full expected page to catch extra members.
        for page in range(1, host_count // MAX_PAGE_SIZE + 2):
            try:
                hosts = self.get_host_list(workspace_name=[name], page=page, per_page=MAX_PAGE_SIZE)
            except HTTPError as error:
                if page == 1 or error.response is None or error.response.status_code != 404:
                    raise
                break
            actual_ids.update(host["id"] for host in hosts)
            if len(hosts) < MAX_PAGE_SIZE:
                break
        return len(actual_ids) == host_count and (expected_ids is None or actual_ids == expected_ids)
