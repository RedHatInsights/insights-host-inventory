# Integration Tests

Tests for Host Based Inventory (HBI) against live stage, prod, or ephemeral environments.
They are excluded from the default `pytest` run.

## Prerequisites

- Python 3.14 and [uv](https://docs.astral.sh/uv/).
- Network access and credentials for the target environment and Vault.
- Kerberos/GSSAPI build dependencies: `gcc`, `krb5-devel`, and `krb5-workstation`
  on Fedora; `build-essential`, `libkrb5-dev`, and `krb5-user` on Debian/Ubuntu.
- A valid Kerberos ticket (`kinit`) for the default Vault login.
- For ephemeral environments, `oc` installed and logged in to the correct cluster.

## Installation and Development

Run commands from the repository root. `uv sync` installs `iqe-library` from the
main checkout at `../../../iqe-library` as an editable dependency. If your checkout
layout differs, update the path in `pyproject.toml` and run `uv lock`.
Install the test dependencies on the host: `dev.dockerfile` and `Dockerfile.upstream`
build contexts do not include the local library checkout required by the dev group.

```bash
uv sync
```

Add live tests under `integration_tests/tests/`. Use the `default_user` fixture to access
the Inventory API client, archive uploader, and shared configuration:

```python
from integration_tests.utils.user import TestUser


def test_list_hosts(default_user: TestUser) -> None:
    response = default_user.hbi_api.get_host_list_response()
    assert response.status_code == 200
```

The session-scoped `default_user` and `default_user_cert` fixtures each manage
their own HTTP session. Use `default_user_cert` for certificate authentication
as the same configured user in Stage or Prod. The session-scoped `secondary_user`
fixture uses the configured default auth mode for the secondary test organization,
when configured. For other users or authentication modes, use the
`build_test_user(config, user=..., auth_type=...)` context manager.

Run static checks without contacting live services:

```bash
uv run ruff check integration_tests
uv run ruff format --check integration_tests
uv run mypy integration_tests
```

## Running Tests

The host staleness lifecycle test temporarily shortens the culling timeout for
every host in the default test organization. Run it only in an exclusive test
organization where every host is disposable. The reaper can delete eligible
hosts regardless of their names.

```bash
# Run the full suite (stage by default)
uv run pytest integration_tests

# Run only the API authentication smoke test
uv run pytest integration_tests/tests/test_smoke.py::test_hosts_status_code
```

At session teardown, the `cleanup_test_resources` fixture removes any custom
staleness settings from the default test organization. It then cleans up the
default and configured secondary test organizations, deleting hosts whose FQDNs
or display names contain `hbi-test` and workspaces whose names start with
`hbi-test`, case-insensitively. This includes resources left by earlier sessions
and applies even when only the authentication smoke test is selected. Use
dedicated test organizations.

### Selecting an Environment

Set `ENV_FOR_DYNACONF` to select `stage`, `prod`, or `ephemeral`:

```bash
# Run the authentication smoke test using Prod's JWT credentials
ENV_FOR_DYNACONF=prod \
  uv run pytest integration_tests/tests/test_smoke.py::test_hosts_status_code

# Target a deployed ephemeral namespace
ENV_FOR_DYNACONF=ephemeral NAMESPACE=ephemeral-example \
  uv run pytest integration_tests
```

Stage and Prod use JWT for user authentication; Basic auth is disabled in both
environments. The Stage smoke test and the Insights client cache tests use
`default_user_cert` for certificate requests. The cache tests skip in ephemeral.
Workspace endpoints, including cleanup, require user authentication.

The ephemeral workspace type checks require a Kessel-backed deployment.
In ephemeral environments, the suite uses `oc` to discover the gateway, SSO, and
Keycloak admin credentials. It provisions the configured users and applies RBAC
grants once per pytest session. The `default_user` fixture uses password-grant JWT
authentication.

`config.ephemeral.namespace` defaults to `null`. Set it in the YAML configuration
or with `DYNACONF_EPHEMERAL__NAMESPACE` to select a namespace explicitly. When
unset, discovery uses `NAMESPACE`, then the current `oc project`. The fallback
does not change the config value or the selected project.

### Ephemeral RBAC users

Use a dedicated test organization. Each user's `rbac` value in the ephemeral
configuration selects a profile from the
[Ansible RBAC user catalog](../scripts/rbac-setup/vars/users.yml). This catalog
defines named roles, custom permissions, and their workspace scopes. As in Stage
and Prod, the tests check `platform.rbac.workspaces` and the tenant's opt-in state
to select the RBAC API. Stage and Prod use the existing grants.

The session setup clears the regular default access group and removes existing
custom memberships for users with a profile. It assigns grants in one group per
user. Teardown removes the temporary groups and roles; prior memberships are
not restored, and the regular default stays empty. The access smoke test compares
a named role, a custom permission, and a user with no grants. Inventory must be
deployed with authorization enabled for the test to distinguish those users.

```bash
ENV_FOR_DYNACONF=ephemeral NAMESPACE=ephemeral-example \
  uv run pytest integration_tests/tests/test_rbac_smoke.py::test_configured_rbac_host_read_access
```

### Reporting to Ibutsu

For a local run, export `IBUTSU_TOKEN` using an Ibutsu API token with write
access to the Insights QE project.

```bash
uv run --isolated --group ibutsu pytest integration_tests/tests \
  --ibutsu https://ibutsu-api.<url>/api \
  --ibutsu-project <ibutsu-project-id> \
  --ibutsu-source host-inventory-integration-local --ibutsu-no-archive
```

The reporting group is installed in a temporary environment for this run.
Jobs that already set `IBUTSU_MODE`, `IBUTSU_PROJECT`, and `IBUTSU_SOURCE`
can omit the corresponding flags. Find the run by source in the Insights QE Ibutsu project.

Results with captured Python logs include a `pytest.log` attachment. Failures
also include `traceback.log`.

To populate the Component and Environment fields, add
`--ibutsu-data component=host_inventory --ibutsu-data env=stage`, using the
actual test environment for `env`.

### Feature Flags

Use `default_user.unleash` to read an evaluated flag in any environment, for example
`default_user.unleash.get_flag("platform.rbac.workspaces", org_id=default_user.org_id)`.
Stage and Prod reads use the user's authenticated ConsoleDot session. For
Prod, unset a previous Basic auth override or set `DYNACONF_HTTP__DEFAULT_AUTH_TYPE=jwt`.
The ConsoleDot smoke test reads an existing flag without requiring a particular value:

```bash
ENV_FOR_DYNACONF=stage uv run pytest integration_tests/tests/test_unleash.py::test_console_feature_flag
ENV_FOR_DYNACONF=prod uv run pytest integration_tests/tests/test_unleash.py::test_console_feature_flag
```

In ephemeral, `default_user.unleash` discovers the namespace's Unleash ingress and tokens
and exposes `create_flag` and `set_flag`. The ephemeral smoke test creates a
unique dummy flag, enables it, checks its value, and disables it:

```bash
ENV_FOR_DYNACONF=ephemeral NAMESPACE=ephemeral-example \
  uv run pytest integration_tests/tests/test_unleash.py
```

### Running an OpenShift Job

With local `oc` logged in to the ephemeral cluster, use `run_cronjob` to run a
deployed CronJob on demand, even when its schedule is suspended. Like ephemeral discovery,
the helper uses `ocviapy` to call the installed `oc` binary:

```python
from integration_tests.utils.oc_jobs import run_cronjob

run_cronjob("host-inventory-reaper", namespace="ephemeral-example")
```

In an ephemeral test, use `EphemeralEnvParser(config.ephemeral.namespace).namespace`
to resolve the same namespace as the suite. Import `EphemeralEnvParser` from
`iqe_library.ephemeral`.

The `oc` user needs permission to read the CronJob and create, read, and delete
Jobs in that namespace. The helper waits up to 180 seconds by default
(`timeout=` sets the wait in seconds). On exit it requests deletion of the
one-off Job without waiting for removal.

Run the ephemeral-only reaper smoke test to check that the Job completes:

```bash
ENV_FOR_DYNACONF=ephemeral NAMESPACE=ephemeral-example \
  uv run pytest integration_tests/tests/test_host_reaper.py
```

### Notification Email

Stage and Prod notification tests register hosts and delete them by ID to verify
the instant email and event log. They also check the latest matching daily digest
for the environment's recipient. Instant tests share temporary behavior groups
that are deleted at teardown. The digest needs an existing behavior group and
daily email subscription. The digest tests look back 26 hours to allow for
delivery around the midnight UTC schedule.

The test account needs permission to manage behavior groups and use the email
integration. A recipient must have the relevant email preference enabled and
receive mail in the inbox configured by `gmail_token` (Gmail authorized-user
JSON from Vault).

The tests are skipped in ephemeral until HBI's ephemeral deployment includes
Notifications. With Notifications deployed, the default-auth registration and
deletion cases can verify the event log without Gmail or email behavior groups.
Certificate and digest cases still require Stage or Prod.

## Configuration and Vault

`integration_tests/config.yaml` defines Inventory-specific settings and users,
on top of shared `iqe-library` defaults. For local overrides, create
`integration_tests/config.local.yaml` and **do not commit it**:

```yaml
stage:
  http:
    timeout: 60
```

Local settings override the checked-in configuration; `DYNACONF_*` environment
variables take precedence over both. Use `__` for nested settings, for example
`DYNACONF_HTTP__TIMEOUT=60`.

Credentials marked with `!from_vault` are fetched lazily when accessed, not during
configuration loading or test collection. The default Vault login uses headless
Kerberos/OIDC with your existing ticket; no browser or Vault CLI is needed.
CI can supply `DYNACONF_VAULT__TOKEN`, or AppRole credentials through
`DYNACONF_VAULT__ROLE_ID` and `DYNACONF_VAULT__SECRET_ID`. A token takes precedence
over AppRole.
