# Host Based Inventory (HBI)

You've arrived at the repo for the backend of the Host Based Inventory (HBI).
If you're looking for API, integration, or user documentation for HBI,
please see the
[Insights Inventory Documentation](https://url.corp.redhat.com/hbi).

## Table of contents

- [Getting started](#getting-started)
    - [Prerequisites](#prerequisites)
    - [Environment setup](#environment-setup)
        - [PostgreSQL configuration](#postgresql-configuration)
        - [Environment variables](#environment-variables)
        - [Create virtual environment](#create-virtual-environment)
        - [Create database data directory](#create-database-data-directory)
        - [Start dependent services](#start-dependent-services)
    - [Run database migrations](#run-database-migrations)
    - [Create Hosts Data](#create-hosts-data)
        - [Using the Enhanced Kafka Producer](#using-the-enhanced-kafka-producer)
        - [Creating groups](#creating-groups)
        - [Using the admin hosts endpoint](#using-the-admin-hosts-endpoint)
    - [Run the export service](#run-the-export-service)
    - [Testing](#testing)
- [Parallel development with worktrees](#parallel-development-with-worktrees)
- [Running the webserver locally](#running-the-webserver-locally)
- [Legacy Support](#legacy-support)
- [Identity](#identity)
    - [API requests](#api-requests)
    - [Using the local Swagger UI to test the API](#using-the-local-swagger-ui-to-test-the-api)
    - [Kafka messages](#kafka-messages)
    - [Identity enforcement](#identity-enforcement)
- [Payload Tracker integration](#payload-tracker-integration)
- [Database migrations](#database-migrations)
- [Container builds](#container-builds)
- [Metrics](#metrics)
- [Documentation](#documentation)
    - [Security audit logging](#security-audit-logging)
- [Release process](#release-process)
    - [Pull request](#1-pull-request)
    - [Latest image and smoke tests](#2-latest-image-and-smoke-tests)
    - [QE Testing in stage environment](#3-qe-testing-in-the-stage-environment)
    - [Promoting to production](#4-promoting-the-image-to-the-production-environment)
    - [Monitoring of deployment](#5-monitoring-of-deployment)
- [Rollback process](#rollback-process)
- [Updating the System Profile](#updating-the-system-profile)
- [Logging System Profile fields](#logging-system-profile-fields)
- [Running ad hoc jobs using a different image](#running-ad-hoc-jobs-using-a-different-image)
- [Debugging local code with services deployed into Kubernetes namespaces](#debugging-local-code-with-services-deployed-into-kubernetes-namespaces)
- [Contributing](#contributing)
- [Claude Code Integration](#claude-code-integration)
    - [Quick Start with Claude Code](#quick-start-with-claude-code)
    - [Hooks](#hooks)
    - [Slash Commands](#slash-commands)
    - [HBI Make Targets](#hbi-make-targets)

## Getting started

### Prerequisites

Before starting, ensure you have the following installed on your system:

- **Podman**: For running containers and services.
- **Python 3.14.x**: The recommended version for this project. `uv sync` prefers a uv-managed CPython 3.14 so extension modules (such as `psycopg2`) can build even when the system interpreter lacks matching `-devel` headers.
- **[uv](https://docs.astral.sh/uv/)**: For managing Python dependencies (`uv sync`, `uv run`, …). Install with your package manager or the [standalone installer](https://docs.astral.sh/uv/getting-started/installation/).

### Environment setup

#### PostgreSQL configuration

Local development also requires the `pg_config` file, which is installed with the postgres developer library.
To install this, use the command appropriate for your system:

##### Fedora/Centos

```bash
sudo dnf install libpq-devel postgresql python3-devel
```

##### Debian/Ubuntu

```bash
sudo apt-get install libpq-dev postgresql python3.14-dev
```

##### MacOS (using Homebrew)

```bash
brew install postgresql@16
```

#### Environment variables

Create a `.env` file in your project root with the following content. Replace placeholders with
appropriate values for your environment.

```bash
cat > ${PWD}/.env<<EOF
# RUNNING HBI Locally
COMPOSE_PROJECT_NAME=hbi
PROMETHEUS_MULTIPROC_DIR=/tmp
BYPASS_RBAC=true
BYPASS_UNLEASH=true
BYPASS_KESSEL=true
# Optional legacy prefix configuration
# PATH_PREFIX="/r/insights/platform"
APP_NAME=inventory
INVENTORY_DB_USER=insights
INVENTORY_DB_PASS=insights
INVENTORY_DB_HOST=localhost
INVENTORY_DB_NAME=insights
INVENTORY_DB_POOL_TIMEOUT=5
INVENTORY_DB_POOL_SIZE=5
INVENTORY_DB_SSL_MODE=""
INVENTORY_DB_SSL_CERT=""
UNLEASH_TOKEN='*:*.dbffffc83b1f92eeaf133a7eb878d4c58231acc159b5e1478ce53cfc'
UNLEASH_CACHE_DIR=./.unleash
UNLEASH_URL=http://localhost:4242/api
# Kafka Export Service Configuration
KAFKA_EXPORT_SERVICE_TOPIC=platform.export.requests
EOF
```

After creating the file, source it to set the environment variables:

```bash
source .env
```

### Create virtual environment

1. **Install dependencies**:

```bash
uv sync --frozen
```

2. **Activate virtual environment**:

```bash
source .venv/bin/activate
```

### Create database data directory

Provide a local directory for database persistence:

```bash
mkdir ~/.pg_data
```

If using a different directory, update the `volumes` section in [dev.yml](dev.yml).

### Start dependent services

All dependent services are managed by Podmam Compose and are listed in the [dev.yml](dev.yml) file.
This includes the web server, MQ server, database, Kafka, and other infrastructure services.

**Note:** This repository uses git submodules (e.g., `librdkafka`). If you haven't already, clone the repository with submodules:

```bash
git clone --recurse-submodules https://github.com/RedHatInsights/insights-host-inventory.git
```

Or, if you've already cloned without submodules, initialize them with:

```bash
git submodule update --init --recursive
```

Start the services with the following command:

```bash
podman compose -f dev.yml up -d
```

The web and MQ servers will automatically start when this command is run.
By default, the database container will use a bit of local storage so that data you enter will persist across multiple
starts of the container.
If you want to destroy that data do the following:

```bash
podman compose -f dev.yml down
rm -r ~/.pg_data # or a another directory you defined in volumes
```

### Run database migrations

```bash
make upgrade_db
```

### Create Hosts Data

- Note: You may need to add a host entry for Kafka:

```bash
echo "127.0.0.1   kafka" | sudo tee -a /etc/hosts
```

To create one host(s), run the following command:

```bash
make run_inv_mq_service_test_producer NUM_HOSTS=800
```

- By default, it creates one host if `NUM_HOSTS` is not specified.
- Optionally, you may need to pass `INVENTORY_HOST_ACCOUNT=5894300` to the command above to override the default `org_id` (`321`)
- Optionally, you may want to create different types of hosts by passing `HOST_TYPE=[sap|rhsm|qpc]`. By default, it will create standard hosts with basic system profile data.

#### Using the Enhanced Kafka Producer

The new Kafka producer supports creating different types of hosts with various configurations:

```bash
# Create default hosts
python utils/kafka_producer.py --num-hosts 10

# Create RHSM hosts
python utils/kafka_producer.py --host-type rhsm --num-hosts 5

# Create QPC hosts
python utils/kafka_producer.py --host-type qpc --num-hosts 3

# Create SAP hosts
python utils/kafka_producer.py --host-type sap --num-hosts 2

# List available host types
python utils/kafka_producer.py --list-types

# Use custom Kafka settings
python utils/kafka_producer.py --host-type sap --num-hosts 5 \
  --bootstrap-servers localhost:29092 \
  --topic platform.inventory.host-ingress
```

**Available Host Types:**
- `default`: Standard hosts with basic system profile data
- `rhsm`: Red Hat Subscription Manager hosts with RHSM-specific facts and metadata
- `qpc`: Quipucords Product Catalog hosts with discovery-specific data
- `sap`: SAP hosts with SAP workloads data in the dynamic system profile

**Environment Variables:**
- `NUM_HOSTS`: Number of hosts to create (default: 1)
- `HOST_TYPE`: Default host type (default: "default")
- `KAFKA_BOOTSTRAP_SERVERS`: Kafka bootstrap servers (default: "localhost:29092")
- `KAFKA_HOST_INGRESS_TOPIC`: Kafka topic for host ingress (default: "platform.inventory.host-ingress")

#### Creating groups

Use `utils.payloads.build_group_payload()` to build a request body for `POST /api/inventory/v1/groups`.
It generates a unique sample name when `name` is omitted. The optional `host_ids` list defaults to
an empty list, so you can create a group before assigning hosts to it.

To create a group containing existing hosts, run the following from the repository root:

```python
import requests

from utils import payloads

group = payloads.build_group_payload(
    name="development-group",
    host_ids=["489c5a7e-3d73-40ec-a873-a5eccebdcd6a"],
)
response = requests.post(
    "http://localhost:8080/api/inventory/v1/groups",
    headers={"x-rh-identity": payloads.apiKey.decode("ascii")},
    json=group,
    timeout=30,
)
response.raise_for_status()
print(response.json())
```

Replace the example UUID with an existing Inventory host ID from the same organization as the
identity configured in `utils/payloads.py`. Use the host's `id`, rather than its `insights_id`.
The request requires `inventory:groups:write` permission when RBAC is enabled.
Group membership is managed through the Groups API; adding a `groups` field to Kafka host
ingress payloads does not assign hosts to a group.

#### Using the admin hosts endpoint

For local development and other non-production environments, you can create or update hosts
directly via `POST /api/inventory/v1/_admin/hosts` instead of publishing to Kafka.

This endpoint is **not** part of the public OpenAPI spec. It is gated by
`INVENTORY_ADMIN_HOSTS_ENABLED` (default `false`). Local `dev.yml` enables it by default.
It must stay disabled in production; set it to `true` only in ephemeral and Stage via
app-interface / Clowder parameters.

Behavior:

- **No `id`** — same as MQ ingress via `add_host`: create a new host, or update an
  existing one matched by canonical facts. Returns `201` on create or `200` on update,
  with `{"id": "<uuid>"}`.
- **With `id`** — update that host by primary key. Returns `200` with that id (`404` if missing).
- No `x-rh-identity` header is required. Identity is derived from the payload `org_id`.
- Persistence and side effects match MQ ingress (DB write, outbox, Kafka host events,
  and new-system-registered notifications on create).

Required payload fields: `org_id`, `reporter`, and at least one ID fact
(`insights_id`, `subscription_manager_id`, or `provider_id` + `provider_type`).

**Create a host:**

```bash
curl -sS -X POST "http://localhost:8080/api/inventory/v1/_admin/hosts" \
  -H "Content-Type: application/json" \
  -d '{
    "org_id": "321",
    "reporter": "puptoo",
    "display_name": "admin-test-host",
    "insights_id": "11111111-1111-1111-1111-111111111111",
    "subscription_manager_id": "22222222-2222-2222-2222-222222222222"
  }'
```

**Update that host** (use the `id` from the create response):

```bash
curl -sS -X POST "http://localhost:8080/api/inventory/v1/_admin/hosts" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "<host-id-from-create>",
    "org_id": "321",
    "reporter": "puptoo",
    "display_name": "admin-test-host-updated",
    "insights_id": "11111111-1111-1111-1111-111111111111",
    "subscription_manager_id": "22222222-2222-2222-2222-222222222222"
  }'
```

If the flag is disabled, the endpoint returns `403`. An unknown `id` returns `404`.
Invalid JSON or payload validation failures return `400`.

For Stage, call the same path through the console API host with a Bearer token:

`https://console.stage.redhat.com/api/inventory/v1/_admin/hosts`

See also the [Admin host create/update](docs/index.md#admin-host-createupdate) section in the HBI docs.

#### Run the Export Service

```bash
source .venv/bin/activate
make run_inv_export_service
```

In another terminal, generate events for the export service with:

```bash
make sample-request-create-export
```

By default, it will send a json format request. To modify the data format, use:

```bash
make sample-request-create-export format=[json|csv]
```

**Want to learn more?** See the [Export Service documentation](https://url.corp.redhat.com/export-service) for details on how the export service works.

### Testing

You can run the tests using pytest:

```bash
pytest --cov=.
```

Or run individual tests:

```bash
# To run all tests in a specific file:
pytest tests/api/auth/test_auth.py
# To run a specific test
pytest tests/api/auth/test_auth.py::test_validate_valid_identity
```

- Note: Ensure DB-related environment variables are set before running tests.

#### IQE Integration Tests

The repository now includes the IQE (Insights QE) test suite in the `iqe-host-inventory-plugin/` directory. These are comprehensive integration tests that cover:
- REST API endpoints (backend tests)
- UI tests (frontend tests)
- Database tests
- Resilience tests
- RBAC tests
- Notifications tests

**Running IQE Tests Locally:**

The IQE tests use a separate uv environment. Set it up with
`uv --project iqe-host-inventory-plugin sync --frozen`, then run tests with
`uv --project iqe-host-inventory-plugin run iqe tests plugin host_inventory ...`.
For detailed instructions, see [docs/IQE.md](docs/IQE.md) and the
[IQE plugin README](iqe-host-inventory-plugin/README.md).

**PR Checks:**

The IQE smoke tests are automatically run as part of the PR check pipeline. When `IQE_INSTALL_LOCAL_PLUGIN=true` (default), the pr_check.sh script:
1. Builds the PR commit image
2. Runs unit tests
3. Deploys to an ephemeral environment
4. Deploys a CJI (ClowdJobInvocation) pod with `--debug-pod` option
5. Copies the local IQE plugin from `iqe-host-inventory-plugin/` to the CJI pod
6. Installs the plugin in editable mode inside the pod
7. Runs IQE smoke tests (tests marked with `smoke`) with your local changes
8. Collects test artifacts

This ensures that every PR is tested with the exact IQE test code in the repository, not the version from Nexus. The local IQE plugin deployment is controlled by the `IQE_INSTALL_LOCAL_PLUGIN` environment variable set in `pr_check_common.sh`.

**How it works:**
- `deploy_ephemeral_env.sh`: Creates the ephemeral namespace and deploys HBI
- `run_cji_with_local_plugin.sh`: Deploys the CJI pod, copies local plugin, installs it, and runs tests
- `post_test_results.sh`: Collects and publishes test results

## Parallel development with worktrees

Need to run multiple branches at the same time, each with their own stack?
The `scripts/worktree.sh` script creates isolated git worktrees with per-worktree Podman Compose stacks,
databases, and virtual environments — no port collisions, no shared DB data.

```bash
# Create a worktree with full stack
./scripts/worktree.sh create my-feature

# List worktrees and their status
./scripts/worktree.sh list

# Tear down everything when done
./scripts/worktree.sh destroy my-feature
```

This is useful for running multiple AI agents on independent branches, parallel feature work, or code review with live stacks.
See the [full documentation](docs/worktree-parallel-development.md)
for details on port allocation, environment variables, and all available commands.

## Running the webserver locally

When running the web server locally for development, the Prometheus configuration is done automatically.
You can run the web server directly using this command:

```bash
python3 run_gunicorn.py
```

Note: If you started services with `podman compose -f dev.yml up -d`, the web server is already running in the `hbi-web` container.

## Legacy support

Some apps still need to use the legacy API path, which by default is `/r/insights/platform/inventory/v1/`.
In case legacy apps require this prefix to be changed, it can be modified using this environment variable:

```bash
export INVENTORY_LEGACY_API_URL="/r/insights/platform/inventory/api/v1"
```

## Identity

### API Requests

When testing the API, set the identity header in curl:

```curl
x-rh-identity: eyJpZGVudGl0eSI6eyJvcmdfaWQiOiJ0ZXN0IiwidHlwZSI6IlVzZXIiLCJhdXRoX3R5cGUiOiJiYXNpYy1hdXRoIiwidXNlciI6eyJ1c2VybmFtZSI6InR1c2VyQHJlZGhhdC5jb20iLCJlbWFpbCI6InR1c2VyQHJlZGhhdC5jb20iLCJmaXJzdF9uYW1lIjoidGVzdCIsImxhc3RfbmFtZSI6InVzZXIiLCJpc19hY3RpdmUiOnRydWUsImlzX29yZ19hZG1pbiI6ZmFsc2UsImlzX2ludGVybmFsIjp0cnVlLCJsb2NhbGUiOiJlbl9VUyJ9fX0=
```

This is the Base64 encoding of:

```json
{
  "identity": {
    "org_id": "test",
    "type": "User",
    "auth_type": "basic-auth",
    "user": {
      "username": "tuser@redhat.com",
      "email": "tuser@redhat.com",
      "first_name": "test",
      "last_name": "user",
      "is_active": true,
      "is_org_admin": false,
      "is_internal": true,
      "locale": "en_US"
    }
  }
}
```

The above header has the "User" identity type, but it's possible to use a "System" type header as well.

```curl
x-rh-identity: eyJpZGVudGl0eSI6eyJvcmdfaWQiOiAidGVzdCIsICJhdXRoX3R5cGUiOiAiY2VydC1hdXRoIiwgInN5c3RlbSI6IHsiY2VydF90eXBlIjogInN5c3RlbSIsICJjbiI6ICJwbHhpMTN5MS05OXV0LTNyZGYtYmMxMC04NG9wZjkwNGxmYWQifSwidHlwZSI6ICJTeXN0ZW0ifX0=
```

This is the Base64 encoding of:

```json
{
  "identity": {
    "org_id": "test",
    "auth_type": "cert-auth",
    "system": {
      "cert_type": "system",
      "cn": "plxi13y1-99ut-3rdf-bc10-84opf904lfad"
    },
    "type": "System"
  }
}
```

If you want to encode other JSON documents, you can use the following command:

```bash
echo -n '{"identity": {"org_id": "0000001", "type": "System"}}' | base64 -w0
```

### Using the local Swagger UI to test the API

The Swagger UI provides an interactive interface for testing the API endpoints locally.

**Prerequisites:**
- Ensure the web service is running (via `podman compose -f dev.yml up -d`)
- The service should be accessible at `http://localhost:8080/api/inventory/v1/ui/`

**Access Swagger UI:**

1. Open your browser and navigate to: `http://localhost:8080/api/inventory/v1/ui/`

2. The Swagger UI will display all available API endpoints with their documentation.

**Testing API Requests:**

By default, RBAC is bypassed in local development (via `BYPASS_RBAC="true"` in
`.env`), so you can make requests without authentication. However, you still
need to provide a valid identity header for some endpoints.

**Option 1: Using the Swagger UI Interface**

1. Add the identity header:
   - Click on "Authorize" (On the top right of the page)
   - Header name: `x-rh-identity`
   - Header value: `eyJpZGVudGl0eSI6eyJvcmdfaWQiOiJ0ZXN0IiwidHlwZSI6IlVzZXIiLCJhdXRoX3R5cGUiOiJiYXNpYy1hdXRoIiwidXNlciI6eyJ1c2VybmFtZSI6InR1c2VyQHJlZGhhdC5jb20iLCJlbWFpbCI6InR1c2VyQHJlZGhhdC5jb20iLCJmaXJzdF9uYW1lIjoidGVzdCIsImxhc3RfbmFtZSI6InVzZXIiLCJpc19hY3RpdmUiOnRydWUsImlzX29yZ19hZG1pbiI6ZmFsc2UsImlzX2ludGVybmFsIjp0cnVlLCJsb2NhbGUiOiJlbl9VUyJ9fX0=`
2. Click on an endpoint (e.g., `GET /hosts`)
3. Click the "Try it out" button
4. Fill in any required parameters
5. Click "Execute"

**Option 2: Using curl (from Swagger UI)**

After configuring your request in the Swagger UI, you can copy the generated curl command and run it directly from your terminal.

**Common Test Identity Headers:**

User identity (for general API testing):
```
x-rh-identity: eyJpZGVudGl0eSI6eyJvcmdfaWQiOiJ0ZXN0IiwidHlwZSI6IlVzZXIiLCJhdXRoX3R5cGUiOiJiYXNpYy1hdXRoIiwidXNlciI6eyJ1c2VybmFtZSI6InR1c2VyQHJlZGhhdC5jb20iLCJlbWFpbCI6InR1c2VyQHJlZGhhdC5jb20iLCJmaXJzdF9uYW1lIjoidGVzdCIsImxhc3RfbmFtZSI6InVzZXIiLCJpc19hY3RpdmUiOnRydWUsImlzX29yZ19hZG1pbiI6ZmFsc2UsImlzX2ludGVybmFsIjp0cnVlLCJsb2NhbGUiOiJlbl9VUyJ9fX0=
```

System identity (for system-level operations):
```
x-rh-identity: eyJpZGVudGl0eSI6eyJvcmdfaWQiOiAidGVzdCIsICJhdXRoX3R5cGUiOiAiY2VydC1hdXRoIiwgInN5c3RlbSI6IHsiY2VydF90eXBlIjogInN5c3RlbSIsICJjbiI6ICJwbHhpMTN5MS05OXV0LTNyZGYtYmMxMC04NG9wZjkwNGxmYWQifSwidHlwZSI6ICJTeXN0ZW0ifX0=
```

**Example: Listing Hosts**

1. Add the `x-rh-identity` header (see above)
2. Navigate to `GET /hosts` endpoint in Swagger UI
3. Click "Try it out"
4. Set query parameters as needed (e.g., `per_page: 10`)
5. Click "Execute"
6. View the response in the "Responses" section

### Kafka Messages

For Kafka messages, the Identity must be set in the `platform_metadata.b64_identity` field.

**Want to learn more?** For comprehensive documentation on message formats, validation, and the host insertion and update flow, see [Host Insertion](https://url.corp.redhat.com/hbi-host-insertion) in the HBI documentation.

### Identity Enforcement

The Identity provided limits access to specific hosts.
For API requests, the user can only access Hosts which have the same Org ID as the provided Identity.
For Host updates via Kafka messages, A Host can only be updated if not only the Org ID matches,
but also the `Host.system_profile.owner_id` matches the provided `identity.system.cn` value.

## Payload Tracker integration

The inventory service integrates with the Payload Tracker service. Configure it using these environment variables:

```bash
KAFKA_BOOTSTRAP_SERVERS=localhost:29092
PAYLOAD_TRACKER_KAFKA_TOPIC=platform.payload-status
PAYLOAD_TRACKER_SERVICE_NAME=inventory
PAYLOAD_TRACKER_ENABLED=true
```

* **Enabled**: Set `PAYLOAD_TRACKER_ENABLED=false` to disable the tracker.
* **Usage**: The tracker logs success or errors for each payload operation. For example, if a payload contains multiple
  hosts and one fails, it's logged as a "processing_error" but doesn't mark the entire payload as failed.

## Database Migrations

Generate new migration scripts with:

```bash
make migrate_db message="Description of your changes"
```

### Running Database Migrations

In managed environments, the database migrations are run by the `run-db-migrations` job.
This job runs once per release, as its name contains the image tag (`run-db-migrations-<IMAGE_TAG>).

## Container Builds

Build local development containers with:

```bash
podman build . -f dev.dockerfile -t inventory:dev
```

* **Note**: Some packages require a subscription. Ensure your host has access to valid RHEL content.

## Metrics

Prometheus integration provides monitoring endpoints:

- `/health`: Liveness probe endpoint.
- `/metrics`: Prometheus metrics endpoint.
- `/version`: Returns build version info.

Cron jobs (`reaper`, `sp-validator`) push metrics to
a [Prometheus Pushgateway](https://github.com/prometheus/pushgateway/) at `PROMETHEUS_PUSHGATEWAY` (default:
`localhost:9091`).

## Documentation

The source of the [HBI documentation](https://url.corp.redhat.com/hbi) is located in the [docs/ folder](docs/). Any change to service behavior must also be reflected in the documentation to keep it up to date.

New files added to the folder will be accessible on the InScope HBI page, but renaming existing files can break direct links.

### Security audit logging

The default logging configuration emits SEC-MON-REQ-1 events as JSON lines on stdout
under `inventory.audit`. For covered operations, event fields, and commit and rollback
timing, see the [HBI audit logging guide](docs/security-audit-logging.md).

## Release process

This section describes the process of getting a code change from a pull request all the way to production.

### 1. Pull request

It all starts with a [pull request](https://github.com/RedHatInsights/insights-host-inventory/pulls).
When a new pull request is opened, some jobs are run automatically.
These jobs are defined in
app-interface [here](https://gitlab.cee.redhat.com/service/app-interface/-/blob/master/data/services/insights/host-inventory/build.yml).

* [host-inventory pr-checker](https://ci.ext.devshift.net/job/RedHatInsights-insights-host-inventory-pr-check) runs the
  following:
    * [database migrations](#database-migrations)
    * [code style checks](#contributing)
    * unit tests
    * smoke (the most important) IQE tests
* `ci.ext.devshift.net PR build - All tests` runs _all_ the IQE tests (with disabled RBAC) on the PR's code.
* `ci.ext.devshift.net PR build - RBAC tests` runs RBAC integration IQE tests on the PR's code.
* [host-inventory build-master](https://ci.ext.devshift.net/job/RedHatInsights-insights-host-inventory-gh-build-master/)
  builds the container image, and pushes it to Quay, where it is scanned for vulnerabilities.

Should any of these fail this is indicated directly on the pull request.

When all of these checks pass and a reviewer approves the changes the pull request can be merged by someone from
the [@RedHatInsights/host-based-inventory-committers](https://github.com/orgs/RedHatInsights/teams/host-based-inventory-committers)
team.

### 2. Latest image and Stage deployment

When a pull request is merged to master, a new container image is built and tagged
as [insights-inventory:latest](https://quay.io/repository/cloudservices/insights-inventory?tab=tags).
This image is then automatically deployed to
the [Stage environment](https://console-openshift-console.apps.crcs02ue1.urby.p1.openshiftapps.com/k8s/cluster/projects/host-inventory-stage).

### 3. QE testing in the stage environment

Once the image lands in the Stage environment, the QE testing can begin.
People in [@team-inventory-dev](https://redhat.enterprise.slack.com/admin/user_groups/S04F8720GKG) run
the full IQE test suite against Stage, and then report the results in
the [#team-insights-inventory channel](https://app.slack.com/client/T026NJJ6Z/CQFKM031T).
Everything that needs to be done before we can do a Prod release is mentioned in the
"Promoting deployments to Prod" section of the
[iqe-host-inventory-plugin README](https://gitlab.cee.redhat.com/insights-qe/iqe-host-inventory-plugin/-/blob/master/README.md#promoting-deployments-to-prod)

### 4. Promoting the image to the production environment

In order to promote a new image to the production environment, it is necessary to update
the [deploy-clowder.yml](https://gitlab.cee.redhat.com/service/app-interface/-/blob/master/data/services/insights/host-inventory/deploy-clowder.yml)
file.
The `ref` parameter on the `prod-host-inventory-prod` namespace needs to be updated to the SHA of the validated image.
Also, if there are new commits in [cyndi-operator](https://github.com/RedHatInsights/cyndi-operator) or
[xjoin-kafka-connect](https://github.com/RedHatInsights/xjoin-kafka-connect) repositories,
those should be deployed together with HBI as well.

#### Using app-interface-bot

If xjoin-kafka-connect doesn't have new commits that need to be deployed (it's a very stable repo,
so deploying new version of it to Prod is very rare), and we don't need to make any app-interface
config changes, it is preferred to use
[app-interface-bot](https://gitlab.cee.redhat.com/osbuild/app-interface-bot) to create the
release MR. This bot automatically scans the repositories and creates a release MR with the latest
commits. It also adds all released PRs and linked Jira cards to the description of the MR,
and it closes the released Jira cards when the app-interface release MR is merged. For that,
the Jira cards need to be mentioned in the PR title, and they have to be in "Release pending" state.

To run the app-interface-bot go to
[pipelines](https://gitlab.cee.redhat.com/osbuild/app-interface-bot/-/pipelines) and click
"New pipeline" in the top right corner of the page. Now select "host-inventory" as `HMS_SERVICE`,
and put "master" (to release the latest commit) to `HOST_INVENTORY_BACKEND` and `CYNDI_OPERATOR`
variables. Also, choose "--force" on the `FORCE` variable. The *FORCE* will skip validation of
GitHub check runs on the commit. We are not running any tests in these checks and they can fail
intermittently, for example because of some unrelated Konflux issue. If any relevant check fails
and a new image is not built or pushed to quay, the app-interface MR checks won't pass and it
won't allow us to merge the release MR anyway. Now you can click "New pipeline"
and the bot will create the release MR for you in a few seconds. When it's done, it will send a
Slack message to `#insights-release` channel with the link to the MR
([example](https://redhat-internal.slack.com/archives/C061D8JQ8BE/p1756802843458909)).

The bot is configured to automatically create these release MRs on Mondays. Every time
it does so, carefully check if the release doesn't include a DB migration. At the time of writing
this documentation, there is a bug in clowder which causes our `run-db-migrations` job to run with
an old image. Because of this, we have to release one commit before the desired one
(e.g. `master - 1`), and then do another release with the desired commit (e.g. `master`).
A PR attempting to fix this is open: [clowder#1779](https://github.com/RedHatInsights/clowder/pull/1779)

If you want to close an MR created by the release bot, trigger a new [pipeline](https://gitlab.cee.redhat.com/osbuild/app-interface-bot/-/pipelines) and
add the MR ID to the `CLOSE_MR` variable.

For the CI pipeline to run tests on your fork, you'll need to add
[@devtools-bot](https://gitlab.cee.redhat.com/devtools-bot) as a Maintainer. See this
[guide](https://docs.gitlab.com/ee/user/project/members/share_project_with_groups.html#sharing-a-project-with-a-group-of-users)
on how to do that.

[Example release MR](https://gitlab.cee.redhat.com/service/app-interface/-/merge_requests/155681)

After the MR has been opened, carefully check all PRs that are going to be released and if everything is
OK and well tested (all Jira cards that are being released are in "Release pending" state, there is
no "On QA" Jira), then ask someone else from the Inventory team to also check the release MR and
approve it by adding a `/lgtm` comment.
Afterward, the MR will be merged automatically and the changes will be deployed to the production environment.
The engineer who approved the MR is then **responsible for monitoring of the rollout of the new image**.

Once that happens,
contact [@team-inventory-dev](https://redhat.enterprise.slack.com/admin/user_groups/S04F8720GKG) and
request the image to be re-tested in the production environment.
The new image will also be tested automatically by the Prod
[testing pipelines](iqe-host-inventory-plugin/README.md#testing-pipelines) (twice daily). Their
results are on the
[Inventory Ibutsu dashboard](https://ibutsu.insights.corp.redhat.com/project/3915c900-85fc-1222-833c-10d51af56f2e/dashboard/7dd36006-01ce-4976-b7b9-a2ef62c613ae).

### 5. Monitoring of deployment

It is essential to monitor the health of the service during and after the production deployment.
A non-exhaustive list of things to watch includes:

- Monitor deployment in:
    - OpenShift
      namespace: [host-inventory-prod](https://console-openshift-console.apps.crcp01ue1.o9m8.p1.openshiftapps.com/k8s/cluster/projects/host-inventory-prod)
        - primarily ensure that the new pods are spun up properly
    - Slack channel: [Inventory Slack Channel](https://app.slack.com/client/T027F3GAJ/C01A49ZGQ05)
        - for any inventory-related Prometheus alerts
    - Grafana
      dashboard: [Inventory Dashboard](https://grafana.app-sre.devshift.net/d/EiIhtC0Wa/inventory?orgId=1&refresh=5m)
        - for any anomalies such as error rate or consumer lag
    - Kibana
      logs <a href="https://kibana.apps.crcp01ue1.o9m8.p1.openshiftapps.com/app/kibana#/discover?_g=(filters:!(),refreshInterval:(pause:!t,value:0),time:(from:now-24h,to:now))&a=(columns:!(_source),filters:!(),index:'43c5fed0-d5ce-11ea-b58c-a7c95afd7a5d',interval:auto,query:(language:lucene,query:'@log_group:%20%22host-inventory-prod%22%20AND%20levelname:%20ERROR'),sort:!(!('@timestamp',desc)))">
      here</a>
        - for any error-level log entries

### Rollback process

Should unexpected problems occur during the deployment,
it is possible to do a rollback.
This is done by updating the ref parameter in `deploy-clowder.yml` to point to the previous commit SHA,
or by reverting the MR that triggered the production deployment.

## Updating the System Profile

When contributing a new field to the [system_profile schema](swagger/system_profile.spec.yaml), please ensure you complete the following steps:

1. Add the new field
2. Annotate the field
    - Add an example of the value(s) you expect to receive using the `example` keyword. For string fields, provide at least 2 unique examples.
    - Add a description of the field. If the field should support `range` or `wildcard` operations when queried against, note that here.
3. Add filtering flags
    - If the field should support wildcard operations in filtering, add `x-wildcard: true`. Defaults to `false` otherwise.
4. Validate the field
    - The field should have the strictest possible validation rules applied to it.
5. Add positive and negative test examples
    - Add examples of valid/invalid values in [tests/utils/valids.py](swagger/inventory-schemas/tests/utils/valids.py) and [tests/utils/invalids.py](swagger/inventory-schemas/tests/utils/invalids.py)respectively.

Before committing, make sure these apps are not going to be negatively affected by the changes as they interact with the system profile.

- RHSM
- Yupana
- Puptoo
- Satellite
- Discovery
- Patch
- Content
- Vulnerability
- Malware
- Remediations
- Compliance
- Image builder
- Digital roadmap
- BU

## Logging System Profile Fields

Use the environment variable SP_FIELDS_TO_LOG to log the System Profile fields of a host.
These fields are logged when adding, updating or deleting a host from inventory.

```bash
SP_FIELDS_TO_LOG="cpu_model,disk_devices"
```

This logging helps with debugging hosts in Kibana.

## Running ad hoc jobs using a different image

There may be a job `ClowdJobInvocation` which requires using a special image that is different
from the one used by the parent application, i.e. host-inventory.
Clowder out-of-the-box does not allow it.
[Running a Special Job](https://url.corp.redhat.com/running-special-job) describes how to accomplish it.

### Debugging local code with services deployed into Kubernetes namespaces

Making local code work with the services running in Kubernetes requires some actions
provided in [Debugging Local Code with Services Deployed into Kubernetes Namespaces](docs/debug_local_code_k8s.md).

## Contributing

### Pre-commit Hooks

The repository uses [pre-commit](https://pre-commit.com) to enforce code style. Install pre-commit hooks:

```bash
pre-commit install
```

If inside the Red Hat network, also ensure `rh-pre-commit` is installed as per
instructions [here](https://url.corp.redhat.com/rh-pre-commit#quickstart-install).

## Claude Code Integration

This project includes [Claude Code](https://claude.ai/code) hooks, slash commands, and make targets that follow the [install-and-maintain](https://github.com/disler/install-and-maintain) pattern for AI-assisted development.

### Quick Start with Claude Code

```bash
# Deterministic setup (hooks run automatically)
make hbi-cldi

# Agentic setup (interactive, runs /hbi-install slash command)
make hbi-cldii

# Agentic maintenance (runs /hbi-maintenance slash command)
make hbi-cldmm
```

Or start Claude Code directly in the repo — the `SessionStart` hook will automatically load your `.env` variables into the session.

### Hooks

Hooks are defined in `.claude/settings.json` and run automatically at specific lifecycle points.

| Hook | Trigger | Script | Purpose |
|------|---------|--------|---------|
| **SessionStart** | Every Claude Code session | `.claude/hooks/session_start.py` | Loads `.env` variables into the Claude session via `CLAUDE_ENV_FILE` |
| **Setup (init)** | `claude --init` | `.claude/hooks/setup_init.py` | Full deterministic setup: prereqs, dirs, deps, Podman, DB migrations, health check |
| **Setup (maintenance)** | `claude --maintenance` | `.claude/hooks/setup_maintenance.py` | Update deps, pull images, restart services, run migrations and style checks |

All hooks output structured JSON using the `hookSpecificOutput` format:

```json
{
  "hookSpecificOutput": {
    "hookEventName": "Setup",
    "additionalContext": "Summary of what happened..."
  }
}
```

Hook logs are written to `.claude/hooks/` (e.g., `setup.init.log`, `setup.maintenance.log`, `session_start.log`).

### Slash Commands

Slash commands are markdown files in `.claude/commands/` that instruct Claude Code to perform multi-step tasks.

| Command | File | Purpose |
|---------|------|---------|
| `/hbi-install` | `.claude/commands/hbi-install.md` | Runs `/hbi-prime` for orientation, then the setup init script, reports results |
| `/hbi-install-hil` | `.claude/commands/hbi-install-hil.md` | Interactive setup — asks preferences for database, deps, and Podman services |
| `/hbi-maintenance` | `.claude/commands/hbi-maintenance.md` | Runs `/hbi-prime` for orientation, then the maintenance script, reports results |
| `/hbi-doctor` | `.claude/commands/hbi-doctor.md` | Health checks all services: Podman, PostgreSQL, Kafka, HBI web, DB migrations, Python env |
| `/hbi-prime` | `.claude/commands/hbi-prime.md` | Quick orientation: reads key files (`CLAUDE.md`, `README.md`, `mk/private.mk`, `dev.yml`), reports project summary |
| `/hbi-api-hosts` | `.claude/commands/hbi-api-hosts.md` | Query and manage hosts (list, get by ID, filter, system profile, tags, update, delete) |
| `/hbi-api-groups` | `.claude/commands/hbi-api-groups.md` | Query and manage groups (list, create, get hosts in group, add/remove hosts, delete) |
| `/hbi-api-tags` | `.claude/commands/hbi-api-tags.md` | Query tags (list active tags, search, per-host tags and counts) |
| `/hbi-api-system-profile` | `.claude/commands/hbi-api-system-profile.md` | Query system profiles (per-host, OS distribution, SAP system data and SIDs) |
| `/hbi-api-staleness` | `.claude/commands/hbi-api-staleness.md` | Query and manage staleness configuration (get, set, reset to defaults) |
| `/hbi-vuln-triage` | `.claude/commands/hbi-vuln-triage.md` | Triage container vulnerability reports: dedup, cross-ref `uv.lock`/Dockerfile, produce Jira-formatted output |

### HBI Make Targets

Custom make targets for development workflows and Claude Code invocations are defined in `mk/private.mk`. List them with:

```bash
make hbi-help
```

**Development workflows:**

| Target | Description |
|--------|-------------|
| `make hbi-up` | Start all Podman Compose services |
| `make hbi-down` | Stop all Podman Compose services |
| `make hbi-logs SERVICE=<name>` | View service logs (optionally for a specific service) |
| `make hbi-migrate` | Run database migrations |
| `make hbi-test ARGS="<extra args>"` | Run tests with coverage |
| `make hbi-style` | Run code style checks |
| `make hbi-deps` | Install Python dependencies |
| `make hbi-health` | Health check the web service |
| `make hbi-ps` | Check Podman container status |
| `make hbi-reset` | Reset development environment (stop services, remove db data) |

**Claude Code invocations:**

| Target | Description |
|--------|-------------|
| `make hbi-cldi` | Deterministic codebase setup (`claude --init`) |
| `make hbi-cldm` | Deterministic codebase maintenance (`claude --maintenance`) |
| `make hbi-cldii` | Agentic setup via `/hbi-install` slash command |
| `make hbi-cldit` | Agentic interactive setup via `/hbi-install-hil` |
| `make hbi-cldmm` | Agentic maintenance via `/hbi-maintenance` slash command |

## GABI Query Tool (interactive and non-interactive)

Send SQL queries to a GABI endpoint either interactively (REPL) or non-interactively (file/stdin). Results can be
displayed as a formatted table, raw JSON, or both.

### Prerequisites

- Logged into your OpenShift cluster via `oc` if using default authentication and URL detection.

### Usage

- Interactive REPL (default environment: prod):
  ```bash
  ./utils/run_gabi_interactive.py --interactive
  ```
- Interactive on stage:
  ```bash
  ./utils/run_gabi_interactive.py --env stage --interactive
  ```
- Explicit URL override (interactive):
  ```bash
  ./utils/run_gabi_interactive.py --url https://gabi-host-inventory-stage.apps.<cluster>/query --interactive
  ```
- Non-interactive from file:
  ```bash
  ./utils/run_gabi_interactive.py --env stage --file query.sql
  ```
- Non-interactive from stdin:
  ```bash
  cat query.sql | ./utils/run_gabi_interactive.py --env stage
  ```
- Output format control:
  ```bash
  # JSON only
  ./utils/run_gabi_interactive.py --file query.sql --format json

  # Both table and JSON
  ./utils/run_gabi_interactive.py --file query.sql --format both
  ```

### Command-Line Arguments

- `--env {prod,stage}`: Chooses the target environment (defaults to prod). Determines the app used for URL derivation.
- `--url <API_ENDPOINT_URL>`: Explicit GABI endpoint. Overrides the derived URL.
- `--auth <AUTH_TOKEN>`: Bearer token. Defaults to token from `oc whoami -t`.
- `--file <SQL_QUERY_FILE>`: Run a single query from a file (non-interactive).
- `--interactive`: Run in REPL mode and enter multiple queries.
- `--format {table,json,both}`: Output as pretty table, raw JSON, or both (default: table).

### Example (interactive)

```bash
./utils/run_gabi_interactive.py --env stage --interactive
Connected to https://gabi-host-inventory-stage.apps.example.com/query
Type 'exit' or 'quit' to end the session.

Enter your SQL query (press Enter on an empty line to submit):
SELECT COUNT(*) FROM hbi.hosts;
```

### Example (non-interactive)

```bash
./utils/run_gabi_interactive.py --env stage --file query.sql --format both
```
