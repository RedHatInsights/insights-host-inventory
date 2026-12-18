#!/usr/bin/env node
// Scheduled retry for the "Approve MintMaker updates" workflow.
//
// The approval workflow is event-driven: for each pull request event it
// waits at most an hour for the required checks and then stops. When those
// checks pass later, nothing retriggers it. This script periodically
// re-evaluates open MintMaker pull requests and re-runs the completed
// approval run that matches the pull request's current head. A rerun
// preserves the original pull_request_target event, so the pinned
// Marketplace approval action keeps working.
//
// This script only reads required-check results and approval-run state; it
// never reruns application tests or image builds, and it never submits
// reviews. Approvals still come exclusively from the pinned action after
// the approval workflow's own gate revalidates the pull request.
//
// Dry-run by default: reruns are only requested when a maintainer has set
// APPROVE_MINTMAKER_MODE=approve.

import { execFileSync } from "node:child_process";
import { appendFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { evaluateRequiredChecks, makeReader } from "./approve-mintmaker.mjs";

const PR_AUTHOR = "red-hat-konflux[bot]";
const ELIGIBILITY_LABEL = "auto-approve";
const BASE_BRANCH = "master";
const WORKFLOW_FILE =
  process.env.MINTMAKER_APPROVAL_WORKFLOW || "approve-mintmaker.yaml";
const RUN_NAME_PATTERN = /^MintMaker approval #(\d+) @ ([0-9a-f]{40})$/;

/**
 * Parse an approval workflow run's display title into the pull request
 * number and head SHA it was triggered for. Returns null for anything that
 * is not an approval run name (fail closed).
 */
export function parseRunName(displayTitle) {
  const match = RUN_NAME_PATTERN.exec(displayTitle || "");
  return match ? { number: Number(match[1]), sha: match[2] } : null;
}

function skip(reason) {
  return { action: "skip", reason };
}

/**
 * Decide whether one pull request needs its approval workflow rerun.
 *
 * `pr` is normalized: { number, state, draft, authorLogin,
 * headRepoFullName, repository, headSha, labels, approvedAtHead }.
 * `runs` are approval workflow runs ({ id, status, display_title }), and
 * `checks` are the pull request's required-check results.
 *
 * Returns { action: "rerun" | "skip", reason, runId? }.
 */
export function decideRetry({ pr, runs, checks }) {
  if (pr.state !== "open" || pr.draft) {
    return skip("pull request must be open and not a draft");
  }
  if (pr.authorLogin !== PR_AUTHOR || pr.headRepoFullName !== pr.repository) {
    return skip("pull request must be Konflux-created in this repository");
  }
  if (!pr.labels.includes(ELIGIBILITY_LABEL)) {
    return skip(`missing "${ELIGIBILITY_LABEL}" label`);
  }
  if (pr.approvedAtHead) {
    return skip("already approved at the current head");
  }
  const own = runs.flatMap(run => {
    const name = parseRunName(run.display_title);
    return name && name.number === pr.number ? [{ ...name, run }] : [];
  });
  if (own.some(entry => entry.run.status !== "completed")) {
    return skip("an approval run is already active for this pull request");
  }
  const candidates = own
    .filter(entry => entry.sha === pr.headSha)
    .sort((a, b) => a.run.id - b.run.id);
  if (candidates.length === 0) {
    return skip(
      "no completed approval run matches the current head; a fresh pull request event is needed",
    );
  }
  const checkResult = evaluateRequiredChecks(checks);
  if (!checkResult.ok) {
    return skip(checkResult.reason);
  }
  const latest = candidates.at(-1).run;
  return {
    action: "rerun",
    runId: latest.id,
    reason: `${checkResult.reason}; rerunning approval run ${latest.id}`,
  };
}

/**
 * Read-only GitHub access for the retry evaluation, plus the single
 * mutating action (requesting a workflow rerun). Injectable for tests.
 */
export function makeRetryClient(
  repository,
  gh = args =>
    execFileSync("gh", args, {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
      timeout: 60000,
      maxBuffer: 8 * 1024 * 1024,
    }),
) {
  return {
    openPulls: () =>
      JSON.parse(
        gh([
          "api",
          "--paginate",
          "--slurp",
          `repos/${repository}/pulls?state=open&base=${BASE_BRANCH}&per_page=100`,
        ]),
      ).flat(),
    runs: () =>
      JSON.parse(
        gh([
          "api",
          "--paginate",
          "--slurp",
          `repos/${repository}/actions/workflows/${WORKFLOW_FILE}/runs?per_page=100`,
        ]),
      ).flatMap(page => {
        if (!Array.isArray(page?.workflow_runs)) {
          throw new Error("Invalid workflow run response: expected workflow_runs array");
        }
        return page.workflow_runs;
      }),
    run: runId =>
      JSON.parse(gh(["api", `repos/${repository}/actions/runs/${runId}`])),
    rerun: runId =>
      gh([
        "api",
        "--method",
        "POST",
        `repos/${repository}/actions/runs/${runId}/rerun`,
      ]),
  };
}

async function main() {
  const repository = process.env.GITHUB_REPOSITORY;
  // The workflow maps the APPROVE_MINTMAKER_MODE repository variable here.
  const dryRun = process.env.APPROVE_MODE !== "approve";
  if (!/^[\w.-]+\/[\w.-]+$/.test(repository || "")) {
    throw new Error("GITHUB_REPOSITORY must be set to owner/repository");
  }
  const client = makeRetryClient(repository);
  const log = message => process.stdout.write(`${message}\n`);
  log(
    `Mode: ${dryRun ? "DRY RUN (no reruns are requested)" : "RETRY"}`,
  );

  const pulls = client
    .openPulls()
    .filter(pull => pull.user?.login === PR_AUTHOR);
  log(
    `Found ${pulls.length} open ${PR_AUTHOR} pull request(s) targeting ${BASE_BRANCH}`,
  );
  const runs = client.runs();

  const summaryRows = [];
  for (const pull of pulls) {
    let outcome;
    try {
      const reader = makeReader(repository, pull.number);
      const details = reader.pr();
      const reviews = reader.list("reviews");
      const headSha = details.head.sha;
      outcome = decideRetry({
        pr: {
          number: pull.number,
          state: details.state,
          draft: details.draft,
          authorLogin: details.user.login,
          headRepoFullName: details.head.repo?.full_name,
          repository,
          headSha,
          labels: details.labels.map(label => label.name),
          approvedAtHead: reviews.some(
            review => review.state === "APPROVED" && review.commit_id === headSha,
          ),
        },
        runs,
        checks: reader.checks(),
      });
      if (outcome.action === "rerun" && !dryRun) {
        // Narrow the race: the run must still be completed and still match
        // this pull request's head immediately before the rerun request.
        const run = client.run(outcome.runId);
        const name = parseRunName(run.display_title);
        if (
          run.status !== "completed" ||
          !name ||
          name.number !== pull.number ||
          name.sha !== headSha
        ) {
          outcome = skip("approval run state changed before the rerun request");
        } else {
          client.rerun(outcome.runId);
        }
      } else if (outcome.action === "rerun") {
        outcome = { ...outcome, action: "dry-run" };
      }
    } catch (error) {
      outcome = skip(`evaluation error: ${error.message}`);
    }
    log(`#${pull.number}: ${outcome.action} — ${outcome.reason}`);
    summaryRows.push(`| #${pull.number} | ${outcome.action} | ${outcome.reason} |`);
  }

  const summaryPath = process.env.GITHUB_STEP_SUMMARY;
  if (summaryPath && summaryRows.length > 0) {
    appendFileSync(
      summaryPath,
      [
        "## MintMaker approval retry decisions",
        "",
        `Mode: ${dryRun ? "dry run" : "retry"}`,
        "",
        "| Pull request | Decision | Reason |",
        "|---|---|---|",
        ...summaryRows,
        "",
      ].join("\n"),
    );
  }
}

if (process.argv[1] && process.argv[1] === fileURLToPath(import.meta.url)) {
  main().catch(error => {
    process.stderr.write(`${error.stack ?? error}\n`);
    process.exit(1);
  });
}
