// node --test .github/scripts/mintmaker-approval-retry.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { delimiter, join } from "node:path";
import { fileURLToPath } from "node:url";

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

test("extracts workflow_runs from real paginated API envelopes", () => {
  const first = run({ id: 11 });
  const latest = run({ id: 42 });
  const pages = [
    { total_count: 2, workflow_runs: [first] },
    { total_count: 2, workflow_runs: [latest] },
  ];
  const client = makeRetryClient(REPOSITORY, () => JSON.stringify(pages));
  assert.deepEqual(client.runs(), [first, latest]);
  assert.equal(decideRetry({ pr: eligiblePr(), runs: client.runs(), checks: CHECKS }).runId, 42);
  assert.deepEqual(makeRetryClient(REPOSITORY, () => '[{"total_count":0,"workflow_runs":[]}]').runs(), []);
  assert.throws(() => makeRetryClient(REPOSITORY, () => '[{"total_count":1}]').runs(), /workflow_runs/);
});

test("CLI honors the workflow's APPROVE_MODE and defaults to dry-run", () => {
  // Exercise the real entrypoint with an isolated fake gh, never GitHub.
  const directory = mkdtempSync(join(tmpdir(), "mintmaker-retry-test-"));
  const log = join(directory, "commands.jsonl");
  const pull = {
    number: 5438, state: "open", draft: false,
    user: { login: "red-hat-konflux[bot]" },
    head: { sha: SHA, repo: { full_name: REPOSITORY } },
    labels: [{ name: "auto-approve" }],
  };
  const path = `repos/${REPOSITORY}`;
  const responses = {
    [`${path}/pulls?state=open&base=master&per_page=100`]: [[pull]],
    [`${path}/actions/workflows/approve-mintmaker.yaml/runs?per_page=100`]: [
      { total_count: 1, workflow_runs: [run({ id: 42 })] },
    ],
    [`${path}/pulls/5438`]: pull,
    [`${path}/pulls/5438/reviews?per_page=100`]: [[]],
    [`${path}/actions/runs/42`]: run({ id: 42 }),
    [`${path}/actions/runs/42/rerun`]: {},
  };
  try {
    writeFileSync(join(directory, "gh"), `#!${process.execPath}
const fs = require("node:fs");
const args = process.argv.slice(2);
fs.appendFileSync(process.env.GH_CALL_LOG, JSON.stringify(args) + "\\n");
const responses = ${JSON.stringify(responses)};
const response = args[0] === "pr" && args[1] === "checks"
  ? ${JSON.stringify(CHECKS)} : responses[args.at(-1)];
if (response === undefined) throw new Error("Unexpected gh command: " + args.join(" "));
process.stdout.write(JSON.stringify(response));
`, { mode: 0o755 });
    for (const mode of [undefined, "dry-run", "approve", "true"]) {
      writeFileSync(log, "");
      const env = {
        ...process.env,
        PATH: `${directory}${delimiter}${process.env.PATH || ""}`,
        GH_CALL_LOG: log,
        GITHUB_REPOSITORY: REPOSITORY,
        GITHUB_STEP_SUMMARY: "", GH_TOKEN: "", GITHUB_TOKEN: "",
        MINTMAKER_APPROVAL_WORKFLOW: "approve-mintmaker.yaml",
        // The old, wrong name must not affect the actual workflow input.
        APPROVE_MINTMAKER_MODE: mode === "approve" ? "dry-run" : "approve",
      };
      if (mode === undefined) delete env.APPROVE_MODE;
      else env.APPROVE_MODE = mode;
      const child = spawnSync(process.execPath, [
        fileURLToPath(new URL("./mintmaker-approval-retry.mjs", import.meta.url)),
      ], { env, encoding: "utf8", timeout: 30000 });
      assert.equal(child.status, 0, child.stderr);
      const commands = readFileSync(log, "utf8").trim().split("\n").map(line => JSON.parse(line));
      const writes = commands.filter(command => command.includes("POST"));
      assert.equal(writes.length, mode === "approve" ? 1 : 0, `mode=${mode}: ${child.stdout}`);
      assert.match(child.stdout, mode === "approve" ? /Mode: RETRY/ : /Mode: DRY RUN/);
      if (mode === "approve") {
        assert.deepEqual(writes[0], ["api", "--method", "POST", `${path}/actions/runs/42/rerun`]);
      }
    }
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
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
