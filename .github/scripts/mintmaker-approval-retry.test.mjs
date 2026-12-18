// node --test .github/scripts/mintmaker-approval-retry.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import {
  parseRunName,
  decideRetry,
  makeRetryClient,
} from "./mintmaker-approval-retry.mjs";

const REPOSITORY = "RedHatInsights/insights-host-inventory";
const SHA = "f31ed84b2eb485016509819c0c3d9ac618fc4c22";
const TITLE = `MintMaker approval #5438 @ ${SHA}`;
const CHECKS = [
  { name: "lints", state: "SUCCESS" },
  { name: "tests", state: "SUCCESS" },
  { name: "rbac-v1", state: "SUCCESS" },
  { name: "enterprise-contract", state: "NEUTRAL" },
];

function run(overrides = {}) {
  return { id: 1, status: "completed", display_title: TITLE, ...overrides };
}

function eligiblePr(overrides = {}) {
  return {
    number: 5438,
    state: "open",
    draft: false,
    authorLogin: "red-hat-konflux[bot]",
    headRepoFullName: REPOSITORY,
    repository: REPOSITORY,
    headSha: SHA,
    labels: ["auto-approve"],
    approvedAtHead: false,
    ...overrides,
  };
}

test("parses approval run names into PR number and head SHA", () => {
  assert.deepEqual(parseRunName(TITLE), { number: 5438, sha: SHA });
});

test("rejects malformed, truncated, foreign, or empty run names", () => {
  for (const title of [null, "", "MintMaker approval #5438",
    `MintMaker approval #5438 @ ${"a".repeat(39)}`,
    `Some workflow #5438 @ ${SHA}`, TITLE.toUpperCase()]) {
    assert.equal(parseRunName(title), null, JSON.stringify(title));
  }
});

test("reruns the latest completed approval run matching the current head", () => {
  const outcome = decideRetry({
    pr: eligiblePr(),
    runs: [run({ id: 11 }), run({ id: 42 })],
    checks: CHECKS,
  });
  assert.equal(outcome.action, "rerun");
  assert.equal(outcome.runId, 42);
  assert.match(outcome.reason, /required checks satisfied/);
});

test("ignores approval runs for other PRs, other heads, and unparseable names", () => {
  const runs = [
    run({ id: 7, display_title: `MintMaker approval #999 @ ${SHA}` }),
    run({ id: 8, display_title: "unknown title" }),
    run({ id: 9, display_title: `MintMaker approval #5438 @ ${"b".repeat(40)}` }),
  ];
  const outcome = decideRetry({ pr: eligiblePr(), runs, checks: CHECKS });
  assert.equal(outcome.action, "skip");
  assert.match(outcome.reason, /fresh pull request event/);
});

test("skips PRs with an active approval run", () => {
  const runs = [run(), run({ id: 2, status: "in_progress" })];
  const outcome = decideRetry({ pr: eligiblePr(), runs, checks: CHECKS });
  assert.equal(outcome.action, "skip");
  assert.match(outcome.reason, /active/);
});

test("skips draft, closed, forked, unlabeled, and already-approved PRs", () => {
  for (const overrides of [{ draft: true }, { state: "closed" },
    { authorLogin: "dependabot[bot]" }, { headRepoFullName: "someone/fork" },
    { labels: [] }, { approvedAtHead: true }]) {
    const outcome = decideRetry({
      pr: eligiblePr(overrides),
      runs: [run()],
      checks: CHECKS,
    });
    assert.equal(outcome.action, "skip", JSON.stringify(overrides));
  }
});

test("skips while required checks are pending, failed, or unreported", () => {
  for (const checks of [[{ name: "tests", state: "PENDING" }],
    [{ name: "tests", state: "FAILURE" }], []]) {
    const outcome = decideRetry({ pr: eligiblePr(), runs: [run()], checks });
    assert.equal(outcome.action, "skip");
  }
});

test("client reads PRs and runs read-only, and reruns via the actions API", () => {
  let args;
  const client = makeRetryClient(REPOSITORY, command => {
    args = command;
    return "[]";
  });
  client.openPulls();
  assert.deepEqual(args, ["api", "--paginate", "--slurp",
    `repos/${REPOSITORY}/pulls?state=open&base=master&per_page=100`]);
  client.runs();
  assert.deepEqual(args, ["api", "--paginate", "--slurp",
    `repos/${REPOSITORY}/actions/workflows/approve-mintmaker.yaml/runs?per_page=100`]);
  client.run(42);
  assert.deepEqual(args, ["api", `repos/${REPOSITORY}/actions/runs/42`]);
  client.rerun(42);
  assert.deepEqual(args, ["api", "--method", "POST",
    `repos/${REPOSITORY}/actions/runs/42/rerun`]);
});

test("workflow wiring: retry is scheduled, read-only until enabled; approval runs are named", () => {
  const retryWorkflow = readFileSync(
    new URL("../workflows/mintmaker-approval-retry.yaml", import.meta.url),
    "utf8",
  );
  assert.match(retryWorkflow, /cron: "17 \*\/6 \* \* \*"/);
  assert.match(retryWorkflow, /actions: write/);
  assert.match(retryWorkflow, /pull-requests: read/);
  assert.doesNotMatch(retryWorkflow, /pull-requests: write/);
  assert.match(retryWorkflow,
    /APPROVE_MODE: \$\{\{ vars\.APPROVE_MINTMAKER_MODE == 'approve' && 'approve' \|\| 'dry-run' \}\}/);
  const approvalWorkflow = readFileSync(
    new URL("../workflows/approve-mintmaker.yaml", import.meta.url),
    "utf8",
  );
  assert.match(approvalWorkflow,
    /run-name: "MintMaker approval #\$\{\{ github\.event\.pull_request\.number \}\} @ \$\{\{ github\.event\.pull_request\.head\.sha \}\}"/);
});
