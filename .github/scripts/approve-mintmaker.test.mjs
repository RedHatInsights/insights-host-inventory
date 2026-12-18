// Unit tests for the MintMaker auto-approval policy.
// Run with: node --test .github/scripts/approve-mintmaker.test.mjs

import test from "node:test";
import assert from "node:assert/strict";

import {
  parseUpdateTypes,
  isEligibleUpdateTypes,
  isAllowedFileChange,
  evaluateRequiredChecks,
  decide,
} from "./approve-mintmaker.mjs";

const RENOVATE_BODY = [
  "This PR contains the following updates:",
  "",
  "| Package | Type | Update | Change |",
  "|---|---|---|---|",
  "| [flask](https://redirect.github.com/pallets/flask) | pip | patch | `3.1.2` -> `3.1.3` |",
  "",
  "---",
].join("\n");

const GROUPED_BODY_WITH_MAJOR = [
  "This PR contains the following updates:",
  "",
  "| Package | Type | Update | Change |",
  "|---|---|---|---|",
  "| [boto3](https://redirect.github.com/boto/boto3) | pip | minor | `1.43.102` -> `1.44.0` |",
  "| [sqlalchemy](https://redirect.github.com/sqlalchemy/sqlalchemy) | pip | major | `2.0.55` -> `3.0.0` |",
  "",
  "---",
].join("\n");

const SUBMODULE_BODY = [
  "This PR contains the following updates:",
  "",
  "| Package | Type | Update | Change |",
  "|---|---|---|---|",
  "| librdkafka | git_submodules | digest | `8aee0d5` -> `7c53168` |",
].join("\n");

test("parseUpdateTypes extracts update types from a Renovate body", () => {
  assert.deepEqual(parseUpdateTypes(RENOVATE_BODY), ["patch"]);
  assert.deepEqual(parseUpdateTypes(SUBMODULE_BODY), ["digest"]);
  assert.deepEqual(parseUpdateTypes(GROUPED_BODY_WITH_MAJOR), [
    "minor",
    "major",
  ]);
});

test("parseUpdateTypes fails closed on missing or malformed tables", () => {
  assert.equal(parseUpdateTypes(null), null);
  assert.equal(parseUpdateTypes("Some unrelated text"), null);
  assert.equal(
    parseUpdateTypes("| Package | Type | Update | Change |\n|---|---|---|---|"),
    null,
  );
  assert.equal(parseUpdateTypes("This PR contains no updates."), null);
});

test("isEligibleUpdateTypes accepts patch, minor, and digest only", () => {
  assert.equal(isEligibleUpdateTypes(["patch"]), true);
  assert.equal(isEligibleUpdateTypes(["minor", "patch"]), true);
  assert.equal(isEligibleUpdateTypes(["digest"]), true);
  assert.equal(isEligibleUpdateTypes(["minor", "major"]), false);
  assert.equal(isEligibleUpdateTypes(["pin"]), false);
  assert.equal(isEligibleUpdateTypes([]), false);
  assert.equal(isEligibleUpdateTypes(null), false);
});

test("isAllowedFileChange accepts only modified dependency-managed files", () => {
  assert.equal(
    isAllowedFileChange({ filename: "pyproject.toml", status: "modified" }),
    true,
  );
  assert.equal(
    isAllowedFileChange({ filename: "uv.lock", status: "modified" }),
    true,
  );
  assert.equal(
    isAllowedFileChange({
      filename: ".github/workflows/checks.yaml",
      status: "modified",
    }),
    true,
  );
  assert.equal(
    isAllowedFileChange({
      filename: ".tekton/insights-host-inventory-push.yaml",
      status: "modified",
    }),
    true,
  );
  assert.equal(
    isAllowedFileChange({ filename: "librdkafka", status: "modified" }),
    true,
  );
  assert.equal(
    isAllowedFileChange({
      filename: "Dockerfile.upstream",
      status: "modified",
    }),
    true,
  );
});

test("isAllowedFileChange rejects source, gitmodules, iqe plugin, and non-modified files", () => {
  assert.equal(
    isAllowedFileChange({ filename: ".gitmodules", status: "modified" }),
    false,
  );
  assert.equal(
    isAllowedFileChange({ filename: "app/models.py", status: "modified" }),
    false,
  );
  assert.equal(
    isAllowedFileChange({
      filename: "iqe-host-inventory-plugin/pyproject.toml",
      status: "modified",
    }),
    false,
  );
  assert.equal(
    isAllowedFileChange({ filename: "pyproject.toml", status: "added" }),
    false,
  );
  assert.equal(
    isAllowedFileChange({ filename: "pyproject.toml", status: "removed" }),
    false,
  );
});

function checkRun(name, { status = "COMPLETED", conclusion = "SUCCESS", required = true } = {}) {
  return { __typename: "CheckRun", name, status, conclusion, isRequired: required };
}

function statusContext(name, { state = "SUCCESS", required = true } = {}) {
  return { __typename: "StatusContext", context: name, state, isRequired: required };
}

test("evaluateRequiredChecks accepts passing, neutral, and skipped required checks", () => {
  const contexts = [
    checkRun("lints"),
    checkRun("tests"),
    checkRun("enterprise-contract", { conclusion: "NEUTRAL" }),
    checkRun("skipped-check", { conclusion: "SKIPPED" }),
    statusContext("some-status"),
  ];
  const result = evaluateRequiredChecks(contexts);
  assert.equal(result.ok, true);
  assert.equal(result.requiredCount, 5);
});

test("evaluateRequiredChecks ignores optional checks entirely", () => {
  const contexts = [
    checkRun("lints"),
    checkRun("rbac-v2", { conclusion: "FAILURE", required: false }),
    checkRun("enterprise-contract", { conclusion: "NEUTRAL" }),
  ];
  assert.equal(evaluateRequiredChecks(contexts).ok, true);
});

test("evaluateRequiredChecks blocks on failed, pending, and missing required checks", () => {
  assert.equal(
    evaluateRequiredChecks([checkRun("lints", { conclusion: "FAILURE" })]).ok,
    false,
  );
  assert.equal(
    evaluateRequiredChecks([checkRun("lints", { status: "IN_PROGRESS" })]).ok,
    false,
  );
  assert.equal(
    evaluateRequiredChecks([statusContext("gate", { state: "PENDING" })]).ok,
    false,
  );
  // Fail closed: nothing required is reported at all.
  assert.equal(evaluateRequiredChecks([]).ok, false);
  assert.equal(
    evaluateRequiredChecks([checkRun("lints", { required: false })]).ok,
    false,
  );
});

const REPOSITORY = "RedHatInsights/insights-host-inventory";
const HEAD_SHA = "f31ed84b2eb485016509819c0c3d9ac618fc4c22";

function eligiblePr(overrides = {}) {
  return {
    number: 5438,
    state: "open",
    draft: false,
    authorLogin: "red-hat-konflux[bot]",
    headRepoFullName: REPOSITORY,
    headSha: HEAD_SHA,
    mergeable: true,
    repository: REPOSITORY,
    labels: ["auto-approve", "dependencies"],
    files: [
      { filename: ".github/workflows/hermetic-updates.yaml", status: "modified" },
    ],
    commitAuthors: [
      "red-hat-konflux[bot]",
      "insights-inventory-bot[bot]",
    ],
    updateTypes: ["patch"],
    checkContexts: [
      checkRun("lints"),
      checkRun("tests"),
      checkRun("rbac-v1"),
      checkRun("enterprise-contract", { conclusion: "NEUTRAL" }),
      checkRun("rbac-v2", { conclusion: "FAILURE", required: false }),
    ],
    reviews: [],
    ...overrides,
  };
}

test("decide approves an eligible bot-only PR with required checks satisfied", () => {
  assert.equal(decide(eligiblePr()).action, "approve");
});

test("decide skips PRs that fail each policy gate", () => {
  assert.match(decide(eligiblePr({ draft: true })).reason, /draft/);
  assert.match(
    decide(eligiblePr({ authorLogin: "dependabot[bot]" })).reason,
    /author/,
  );
  assert.match(decide(eligiblePr({ headRepoFullName: "jramos123/insights-host-inventory" })).reason, /fork/);
  assert.match(decide(eligiblePr({ labels: ["dependencies"] })).reason, /label/);
  assert.match(decide(eligiblePr({ mergeable: false })).reason, /conflicts/);
  assert.match(
    decide(eligiblePr({ updateTypes: ["minor", "major"] })).reason,
    /ineligible/,
  );
  assert.match(
    decide(
      eligiblePr({
        files: [
          { filename: "pyproject.toml", status: "modified" },
          { filename: ".gitmodules", status: "modified" },
        ],
      }),
    ).reason,
    /beyond allowed dependency files/,
  );
  assert.match(
    decide(eligiblePr({ commitAuthors: ["fstavela"] })).reason,
    /outside the allowed bots/,
  );
  assert.match(
    decide(
      eligiblePr({
        reviews: [{ state: "CHANGES_REQUESTED", commitId: HEAD_SHA }],
      }),
    ).reason,
    /change-request/,
  );
  assert.match(
    decide(
      eligiblePr({
        reviews: [{ state: "APPROVED", commitId: HEAD_SHA }],
      }),
    ).reason,
    /already approved/,
  );
  assert.match(
    decide(
      eligiblePr({
        checkContexts: [
          checkRun("lints"),
          checkRun("tests", { conclusion: "FAILURE" }),
        ],
      }),
    ).reason,
    /required checks not satisfied/,
  );
  // An approval for an older commit does not count as current approval.
  assert.equal(
    decide(
      eligiblePr({
        reviews: [{ state: "APPROVED", commitId: "0" + HEAD_SHA.slice(1) }],
      }),
    ).action,
    "approve",
  );
});
