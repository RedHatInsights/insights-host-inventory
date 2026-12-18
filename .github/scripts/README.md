# MintMaker dependency approval automation

MintMaker (Renovate) identifies eligible dependency updates. The approval
workflow waits for GitHub-required checks, then uses the pinned
[bot-only approval action](https://github.com/marketplace/actions/auto-approve-bot-only-prs)
to submit a review as `github-actions[bot]` with `GITHUB_TOKEN`.
Existing GitHub/Renovate auto-merge settings determine whether an approved PR
is merged. No custom GitHub App or PAT is needed for approval.

**Dry-run is the default.** Only a maintainer should enable real approvals
after confirming the prerequisites below.

## Components

| Component | Purpose |
|---|---|
| [Renovate configuration](../../renovate.json) | Labels eligible updates `auto-approve` |
| [Approval workflow](../workflows/approve-mintmaker.yaml) | Runs the gate and the pinned Marketplace action |
| [Eligibility gate](approve-mintmaker.mjs) | Reads PR metadata and required checks; never submits reviews |
| [Gate tests](approve-mintmaker.test.mjs) | Exercise policy, waiting, API handling, and workflow wiring |
| [Scheduled retry workflow](../workflows/mintmaker-approval-retry.yaml) | Reconsiders completed approval runs after CI finishes late |
| [Retry helper](mintmaker-approval-retry.mjs) / [retry tests](mintmaker-approval-retry.test.mjs) | Select matching PR/head runs and exercise dry-run and enabled behavior |

## Approval flow

```mermaid
flowchart TD
    Event["PR opened, updated, reopened, or labeled"] --> Eligible{"Eligible Konflux PR?<br/>Allowed bots, label, update types and files"}
    Eligible -->|No| Skip["Skip without approval"]
    Eligible -->|Yes| Checks["Read required PR checks only"]
    Checks --> Passed{"Required checks satisfied?"}
    Passed -->|No| Deadline{"One-hour limit reached?"}
    Deadline -->|No| Wait["Wait two minutes"]
    Wait --> Checks
    Deadline -->|Yes| Stop["Stop without approval"]
    Passed -->|Yes| Enabled{"Approval mode enabled?"}
    Enabled -->|No| DryRun["Dry run: log eligibility only"]
    Enabled -->|Yes| Recheck{"Head unchanged and<br/>eligibility and required checks still satisfied?"}
    Recheck -->|No| Skip
    Recheck -->|Yes| Approve["Pinned bot-only Marketplace action<br/>Approve using GITHUB_TOKEN"]
    Approve --> Merge["Existing GitHub / Renovate auto-merge<br/>Only where configured and permitted"]
```

### Eligibility

- The PR is open, non-draft, from this repository, and targets `master`.
- The PR author is `red-hat-konflux[bot]`.
- Every commit is associated with `red-hat-konflux[bot]` or
  `insights-inventory-bot[bot]`. The latter is used by the existing branch-update
  automation. The gate checks GitHub account logins rather than trusting the
  action's author-name/email fallback.
- Renovate has applied the `auto-approve` label. This is an eligibility signal,
  not a built-in GitHub label or a substitute for the other gates.
- Every Renovate update-table row is eligible. Groups containing major or
  unrecognized update types are rejected.
- Changes are confined to allowed, modified dependency-managed paths.
  Application source, `.gitmodules`, additions, removals, and renames are excluded.
- The PR has no merge conflict or outstanding change request and has not already
  been approved at its current head.

| Ecosystem | Eligible update types |
|---|---|
| Root Python project | Minor and patch |
| GitHub Actions | Minor and patch |
| Docker | Existing UBI runtime base-image digest policy |
| Tekton | Minor, patch, and digest |
| Existing `librdkafka` submodule | Commit/digest updates; no URL changes |

The IQE plugin project and other update types remain outside this approval policy.

### Required checks and timing

The gate uses `gh pr checks --required --json name,state`; it does not maintain a
hardcoded list of check names. `SUCCESS`, `NEUTRAL`, and `SKIPPED` satisfy the gate.
Other reported required outcomes block it. Empty or unreadable required-check
results do not enable approval. GitHub's protections remain the final authority
on which checks must report before merging.

**Optional failures and pending optional checks are ignored.** A production-image
build failure only blocks approval if maintainers mark that check required.

The workflow waits at most **60 minutes**, checking every **two minutes**. If the
wait expires, approval is skipped. The final approval job repeats the eligibility
and current-head checks without waiting.

New PR commits, merging `master` into the PR branch, reopening, readiness,
label changes, and PR edits can start a new evaluation. A push to `master` alone,
or CI finishing later, does not directly restart this workflow. Without a
separate retry workflow, use **Actions → Re-run all jobs** after a timeout.
An old event whose head no longer matches the PR is skipped.

## Scheduled retries

The retry workflow runs every **six hours at minute 17 UTC** (`17 */6 * * *`).
A maintainer can also dispatch **MintMaker approval retry** manually from
Actions; select `master` to use the deployed version. GitHub schedules can be
delayed, so this is a recovery mechanism rather than an exact timer.

### Retry flow

```mermaid
flowchart TD
    Schedule["Every six hours at minute 17 UTC<br/>or manual dispatch"] --> List["List open Konflux PRs targeting master"]
    List --> Eligible{"Same-repository, non-draft PR<br/>with auto-approve label?"}
    Eligible -->|No| Skip["Skip this PR for this cycle"]
    Eligible -->|Yes| Approved{"Already approved at current head?"}
    Approved -->|Yes| Skip
    Approved -->|No| Active{"Approval run queued, running, or waiting?"}
    Active -->|Yes| Skip
    Active -->|No| Required{"Required PR checks satisfied?"}
    Required -->|No| Skip
    Required -->|Yes| Match{"Completed approval run matches<br/>PR number and current head SHA?"}
    Match -->|No| Fresh["Skip: fresh PR event needed"]
    Match -->|Yes| Enabled{"Approval mode enabled?"}
    Enabled -->|No| DryRun["Dry run: log intended rerun only"]
    Enabled -->|Yes| Recheck{"Selected run still completed<br/>and matching?"}
    Recheck -->|No| Skip
    Recheck -->|Yes| Rerun["Rerun original approval workflow<br/>Preserve original PR-event payload"]
    Rerun --> Accepted{"GitHub accepts rerun request?"}
    Accepted -->|No| Error["Log error; no approval submitted"]
    Accepted -->|Yes| Approval["Full approval gate revalidation"]
    Approval -->|If still eligible and enabled| Action["Bot-only Marketplace action submits approval"]
```

The scheduler reads required checks, reviews, and approval-workflow runs. It
skips PRs already approved at their current head, PRs with any recognized active
approval run, and PRs whose required results are unsatisfied or unavailable.
Optional check failures remain irrelevant.

Approval runs are identified by:

```text
MintMaker approval #<PR number> @ <head SHA>
```

This is deliberate: a `pull_request_target` run's own `head_sha` can describe
the base branch, not the PR revision. A completed run must match both the PR
number and its current head. The selected run's state is checked again before
requesting the rerun.

The request reruns **all jobs in the approval workflow**, preserving the
original PR-event payload required by the Marketplace action. The gate and its
policy unit tests run again. **Application tests and image builds are not
rerun**; only their required-check results are inspected.

The retry job has `actions: write` to request reruns, but only
`pull-requests: read`; it cannot submit review approvals itself. It shares the
same `APPROVE_MINTMAKER_MODE` repository variable as the approval workflow.
In dry-run mode it records intended reruns without requesting them.

## Maintainer setup

Before enabling approval, a maintainer must:

1. Confirm organization/repository policy permits **Allow GitHub Actions to
   create and approve pull requests**, under **Settings → Actions → General →
   Workflow permissions**.
2. Confirm the intended Konflux production-image build is a required PR check.
   The GitHub container-publish workflow builds `Dockerfile.upstream`; it is not
   the Konflux production build using the root `Dockerfile`.
3. Confirm the pinned third-party action is permitted by organization policy and
   `github-actions[bot]` can satisfy the review rules without a bypass.
4. Review dry-run decisions in the workflow's job summaries and the limitations
   below.
5. Set the repository **Actions variable** `APPROVE_MINTMAKER_MODE` to `approve`.
   Leave it unset or use another value to keep approval disabled.

The workflow maps that repository variable to the helper's `APPROVE_MODE`
environment variable. No workflow changes repository protections or enables its
own permissions administratively.

The waiting job has read-only permissions. Only the final approval job has
`pull-requests: write`. Both check out the trusted PR base SHA, not PR code, and
disable persisted checkout credentials.

## Local testing

Run commands from the repository root. Unit tests need **Node.js 22+**, but no
GitHub credentials or Python application dependencies:

```bash
node --test .github/scripts/*.test.mjs
```

Alternatively, with Podman:

```bash
podman run --rm \
  -v "$PWD:/repo:ro" -w /repo \
  docker.io/library/node:22-alpine \
  node --test .github/scripts/*.test.mjs
```

To evaluate a real PR, install Node.js and the GitHub CLI locally, authenticate
with `gh auth login`, and replace `5438` in both places below as needed:

```bash
GITHUB_REPOSITORY=RedHatInsights/insights-host-inventory \
PR_NUMBER=5438 \
PR_HEAD_SHA="$(gh api \
  repos/RedHatInsights/insights-host-inventory/pulls/5438 \
  --jq '.head.sha')" \
WAIT_TIMEOUT_SECONDS=0 \
APPROVE_MODE=dry-run \
node .github/scripts/approve-mintmaker.mjs
```

This performs one read-only evaluation without waiting. The helper cannot submit
reviews, even when invoked locally with `APPROVE_MODE=approve`. A result such as
`missing auto-approve label` is a valid policy rejection, not a test failure.
Actual review submission belongs exclusively to the workflow's Marketplace
action. The unit tests also run in **Checks → mintmaker-policy**.

### Retry dry-run against GitHub

With the same local Node.js and authenticated `gh` CLI prerequisites:

```bash
GITHUB_REPOSITORY=RedHatInsights/insights-host-inventory \
APPROVE_MODE=dry-run \
node .github/scripts/mintmaker-approval-retry.mjs
```

The approval workflow must already exist on GitHub, and named approval runs
must have been created by PR events for the scheduler to find a match. Before
deployment, a workflow lookup may return HTTP 404; before named runs exist,
the helper reports that a fresh PR event is needed.

Unlike the eligibility gate, the retry helper **can request real reruns** when
`APPROVE_MODE=approve`. Keep `APPROVE_MODE=dry-run` for local inspection. Its CLI
regression tests use an isolated fake `gh` executable, including for enabled-mode
tests, so running the unit tests never requests real reruns or submits reviews.

## Limitations

- The pinned action does not accept an expected head SHA or `commit_id`.
  Revalidation and per-PR concurrency reduce, but cannot eliminate, a change
  between validation and review submission. This is not SHA-bound approval.
  Required-check enforcement and stale-review dismissal remain essential.
- The action requires a PR-event payload, so approval uses `pull_request_target`.
  It cannot be invoked directly by a schedule or a PR-number dispatch input.
- There is no automatic repair of failed application checks. The automation only
  evaluates their required results; it does not rerun tests or rebuild images.
- GitHub limits workflow reruns to 30 days after the initial run and at most
  50 reruns. Out-of-limit or otherwise rejected requests are logged as errors
  for that PR, without submitting approval; a fresh PR event may be needed.
- Run discovery, state validation, and requesting a rerun are not atomic.
  A fresh PR event can race the scheduler. Per-PR concurrency and head checks
  still apply; an unexpected cancellation can require another scheduled cycle
  or manual rerun. The retry does not guarantee race-free scheduling.
