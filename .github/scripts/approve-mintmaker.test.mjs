// node --test .github/scripts/approve-mintmaker.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  parseUpdateTypes, isEligibleUpdateTypes, isAllowedFileChange,
  evaluateRequiredChecks, decide, waitForEligibility, makeReader, evaluatePullRequest,
} from "./approve-mintmaker.mjs";

const REPOSITORY = "RedHatInsights/insights-host-inventory";
const SHA = "f31ed84b2eb485016509819c0c3d9ac618fc4c22";
const BODY = [
  "This PR contains the following updates:", "",
  "| Package | Type | Update | Change |", "|---|---|---|---|",
  "| create-pull-request | action | patch | `v8.1.3` → `v8.1.4` |", "", "---",
].join("\n");
const SUBMODULE_BODY = [
  "| Package | Update | Change |", "|---|---|---|",
  "| librdkafka | digest | `8013361` → `8aee0d5` |",
].join("\n");
const CHECKS = [
  { name: "lints", state: "SUCCESS" },
  { name: "tests", state: "SUCCESS" },
  { name: "rbac-v1", state: "SUCCESS" },
  { name: "enterprise-contract", state: "NEUTRAL" },
];

function eligible(overrides = {}) {
  return {
    state: "open", draft: false, baseRefName: "master", mergeable: true,
    authorLogin: "red-hat-konflux[bot]", repository: REPOSITORY,
    headRepoFullName: REPOSITORY, headSha: SHA, expectedHeadSha: SHA,
    labels: ["auto-approve"], updateTypes: ["patch"], metadataComplete: true,
    files: [{ filename: ".github/workflows/hermetic-updates.yaml", status: "modified" }],
    commitAuthors: ["red-hat-konflux[bot]", "insights-inventory-bot[bot]"],
    reviews: [], requiredChecks: CHECKS,
    ...overrides,
  };
}

test("parses actual Renovate action and submodule table formats", () => {
  assert.deepEqual(parseUpdateTypes(BODY), ["patch"]);
  assert.deepEqual(parseUpdateTypes(SUBMODULE_BODY), ["digest"]);
  assert.deepEqual(parseUpdateTypes(BODY.replace("patch", "minor")), ["minor"]);
});

test("missing, empty, and malformed update tables fail closed", () => {
  for (const body of [null, "", "unrelated text", BODY.replace("|---|---|---|---|", "not a separator"),
    BODY.split("\n").slice(0, 4).join("\n"), BODY.replace("action | patch", "patch")]) {
    assert.equal(parseUpdateTypes(body), null);
  }
});

test("major, mixed, pin, and unknown update types are ineligible", () => {
  const grouped = BODY.replace("\n\n---", "\n| other | action | major | `v1` → `v2` |\n\n---");
  assert.deepEqual(parseUpdateTypes(grouped), ["patch", "major"]);
  for (const types of [parseUpdateTypes(grouped), ["pin"], ["replacement"], ["unknown"], [], null]) {
    assert.equal(isEligibleUpdateTypes(types), false);
  }
  assert.equal(isEligibleUpdateTypes(["patch", "minor", "digest"]), true);
});

test("allows modified dependency paths, not sources, URLs, additions or renames", () => {
  for (const filename of ["pyproject.toml", "uv.lock", "Dockerfile", "Dockerfile.upstream",
    "dev.dockerfile", "librdkafka", ".github/workflows/checks.yaml", ".tekton/build.yml"]) {
    assert.equal(isAllowedFileChange({ filename, status: "modified" }), true, filename);
  }
  for (const filename of ["app/models.py", ".gitmodules", ".github/workflows/helper.sh",
    ".github/scripts/approve-mintmaker.mjs", "iqe-host-inventory-plugin/pyproject.toml"]) {
    assert.equal(isAllowedFileChange({ filename, status: "modified" }), false, filename);
  }
  for (const status of ["added", "removed", "renamed"]) {
    assert.equal(isAllowedFileChange({ filename: "pyproject.toml", status }), false);
  }
});

test("accepts GitHub-successful, neutral and skipped required checks", () => {
  assert.equal(evaluateRequiredChecks([...CHECKS, { name: "conditional", state: "SKIPPED" }]).ok, true);
});

test("pending, failed, cancelled, missing and unknown required results block", () => {
  for (const state of ["PENDING", "QUEUED", "IN_PROGRESS", "FAILURE", "CANCELLED",
    "TIMED_OUT", "ACTION_REQUIRED", "STALE", "ERROR", "EXPECTED", undefined]) {
    assert.equal(evaluateRequiredChecks([{ name: "tests", state }]).ok, false, state);
  }
  assert.equal(evaluateRequiredChecks([]).ok, false);
  assert.equal(evaluateRequiredChecks(null).ok, false);
});

test("#5438-style Konflux and inventory-bot commits pass the policy", () => {
  assert.equal(decide(eligible()).action, "eligible");
});

test("rejects closed, draft, wrong-base, fork, and non-Konflux-created PRs", () => {
  for (const overrides of [{ state: "closed" }, { draft: true }, { baseRefName: "foreman-5.0" },
    { headRepoFullName: "someone/fork" }, { authorLogin: "insights-inventory-bot[bot]" },
    { authorLogin: "dependabot[bot]" }, { labels: [] }, { mergeable: false }]) {
    assert.equal(decide(eligible(overrides)).action, "skip", JSON.stringify(overrides));
  }
});

test("rejects human and unlinked authors even if the action could match their name/email", () => {
  for (const commitAuthors of [["a-human"], [null], [undefined], []]) {
    assert.equal(decide(eligible({ commitAuthors })).action, "skip");
  }
  assert.equal(decide(eligible({ metadataComplete: false })).action, "skip");
});

test("rejects changed head, unsafe files, missing or mixed update classification", () => {
  for (const overrides of [{ headSha: "a".repeat(40) }, { updateTypes: ["patch", "major"] },
    { updateTypes: null }, { files: [] }, { files: [{ filename: ".gitmodules", status: "modified" }] }]) {
    assert.equal(decide(eligible(overrides)).action, "skip");
  }
});

test("respects active change requests, resolved requests and existing current approvals", () => {
  const request = { user: { login: "reviewer" }, state: "CHANGES_REQUESTED", commit_id: SHA };
  assert.equal(decide(eligible({ reviews: [request] })).action, "skip");
  const approved = { ...request, state: "APPROVED" };
  assert.equal(decide(eligible({ reviews: [approved] })).action, "skip");
  assert.equal(decide(eligible({ reviews: [request, { ...request, state: "DISMISSED" }] })).action, "eligible");
  assert.equal(decide(eligible({ reviews: [{ ...approved, commit_id: "old" }] })).action, "eligible");
  assert.equal(decide(eligible({ reviews: [request, { ...approved, commit_id: "old" }] })).action, "eligible");
});

test("waits for required checks, but never treats a missing set as passed", async () => {
  let clock = 0;
  const results = [{ action: "wait", reason: "no checks yet" }, { action: "wait", reason: "pending" }, { action: "eligible" }];
  const outcome = await waitForEligibility({ inspect: () => results.shift(), timeoutMs: 1000,
    intervalMs: 100, now: () => clock, sleep: ms => { clock += ms; }, log: () => {} });
  assert.equal(outcome.action, "eligible");
  assert.equal(clock, 200);
});

test("check waiting is bounded and a zero timeout performs one evaluation", async () => {
  let clock = 0;
  let count = 0;
  const outcome = await waitForEligibility({ inspect: () => { count++; return { action: "wait", reason: "failed required check" }; },
    timeoutMs: 250, intervalMs: 100, now: () => clock, sleep: ms => { clock += ms; }, log: () => {} });
  assert.equal(outcome.action, "skip");
  assert.equal(clock, 250);
  assert.equal(count, 4);
  let attempts = 0;
  assert.equal((await waitForEligibility({ inspect: () => { attempts++; return { action: "wait", reason: "pending" }; } })).action, "skip");
  assert.equal(attempts, 1);
});

test("new head or other disqualification terminates the wait; API errors propagate", async () => {
  const results = [{ action: "wait", reason: "pending" }, { action: "skip", reason: "head changed" }];
  assert.equal((await waitForEligibility({ inspect: () => results.shift(), timeoutMs: 1000,
    sleep: () => {}, log: () => {} })).reason, "head changed");
  await assert.rejects(waitForEligibility({ inspect: () => { throw new Error("API denied"); } }), /API denied/);
});

function apiReader(overrides = {}) {
  return {
    pr: () => ({ state: "open", draft: false, base: { ref: "master" }, mergeable: true,
      user: { login: "red-hat-konflux[bot]" }, head: { sha: SHA, repo: { full_name: REPOSITORY } },
      labels: [{ name: "auto-approve" }], body: BODY, changed_files: 1, commits: 2 }),
    list: resource => ({
      files: [{ filename: ".github/workflows/hermetic-updates.yaml", status: "modified" }],
      commits: [{ sha: "first", author: { login: "red-hat-konflux[bot]" } },
        { sha: SHA, author: { login: "insights-inventory-bot[bot]" } }],
      reviews: [],
    })[resource],
    checks: () => CHECKS,
    ...overrides,
  };
}

test("rechecks metadata and required results after waiting, without submitting reviews", async () => {
  let checksRead = 0;
  const reader = apiReader({ checks: () => { checksRead++; return CHECKS; } });
  const outcome = await evaluatePullRequest({ reader, repository: REPOSITORY, expectedHeadSha: SHA });
  assert.equal(outcome.action, "eligible");
  assert.equal(checksRead, 2);
});

test("a changed head between the check and final metadata refresh never enables the action", async () => {
  const original = apiReader();
  let reads = 0;
  const reader = { ...original, pr: () => {
    reads++;
    const pr = original.pr();
    if (reads > 1) pr.head.sha = "b".repeat(40);
    return pr;
  } };
  assert.equal((await evaluatePullRequest({ reader, repository: REPOSITORY, expectedHeadSha: SHA })).action, "skip");
});

test("required checks becoming pending again prevents the approval action", async () => {
  let reads = 0;
  const reader = apiReader({ checks: () => ++reads === 1 ? CHECKS : [{ name: "tests", state: "PENDING" }] });
  assert.equal((await evaluatePullRequest({ reader, repository: REPOSITORY, expectedHeadSha: SHA })).action, "skip");
});

test("missing file/commit pages are not accepted", async () => {
  const original = apiReader();
  const reader = { ...original, list: resource => resource === "commits" ? original.list(resource).slice(0, 1) : original.list(resource) };
  assert.equal((await evaluatePullRequest({ reader, repository: REPOSITORY, expectedHeadSha: SHA })).action, "skip");
});

test("reads exactly GitHub-required checks; optional failures are not queried as gates", () => {
  let args;
  const reader = makeReader(REPOSITORY, 5438, command => { args = command; return JSON.stringify(CHECKS); });
  assert.equal(evaluateRequiredChecks(reader.checks()).ok, true);
  assert.deepEqual(args, ["pr", "checks", "5438", "--repo", REPOSITORY, "--required", "--json", "name,state"]);
});

test("uses fully paginated read-only APIs for commit/file/review gates", () => {
  let args;
  const reader = makeReader(REPOSITORY, 5438, command => { args = command; return '[[{"id":1}],[{"id":2}]]'; });
  assert.deepEqual(reader.list("commits"), [{ id: 1 }, { id: 2 }]);
  assert.deepEqual(args, ["api", "--paginate", "--slurp", `repos/${REPOSITORY}/pulls/5438/commits?per_page=100`]);
});

test("no reported checks stay blocked; permissions/network/parsing failures never enable approval", () => {
  for (const stderr of ["no required checks reported on branch", "no checks reported on branch"]) {
    const reader = makeReader(REPOSITORY, 5438, () => { throw Object.assign(new Error("gh failed"), { stderr }); });
    assert.equal(evaluateRequiredChecks(reader.checks()).ok, false);
  }
  for (const stderr of ["HTTP 403: denied", "network connection refused"]) {
    const reader = makeReader(REPOSITORY, 5438, () => { throw Object.assign(new Error("gh failed"), { stderr }); });
    assert.throws(() => reader.checks(), /gh failed/);
  }
  assert.throws(() => makeReader(REPOSITORY, 5438, () => "not JSON").checks());
});

test("workflow uses the pinned Marketplace action, defaults to dry-run, and checks out only trusted base code", () => {
  const workflow = readFileSync(new URL("../workflows/approve-mintmaker.yaml", import.meta.url), "utf8");
  assert.match(workflow, /uses: dfodeker\/auto-approve-PRs@cdd5ffd99d2f5547b30c1a806850c5e4bd173c9f/);
  assert.match(workflow, /pull_request_target:/);
  assert.doesNotMatch(workflow, /^\s+(workflow_run|schedule|workflow_dispatch):/m);
  assert.match(workflow, /vars\.APPROVE_MINTMAKER_MODE == 'approve'/);
  assert.match(workflow, /if: steps\.recheck\.outputs\.eligible == 'true'/);
  const refs = [...workflow.matchAll(/^\s+ref: (.+)$/gm)].map(match => match[1]);
  assert.equal(refs.length, 2);
  assert.ok(refs.every(ref => ref === "${{ github.event.pull_request.base.sha }}"));
  assert.match(workflow, /pull-requests: read/);
  assert.match(workflow, /pull-requests: write/);
  const helper = readFileSync(new URL("./approve-mintmaker.mjs", import.meta.url), "utf8");
  assert.doesNotMatch(helper, /createReview|commit_id:\s*rollup|fetch\(/);
});
