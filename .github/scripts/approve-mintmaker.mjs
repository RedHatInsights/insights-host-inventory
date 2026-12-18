#!/usr/bin/env node
// Read-only eligibility/required-check gate for dfodeker/auto-approve-PRs.
// This helper never submits reviews. The pinned Marketplace action is the
// workflow's only approval implementation.
import { execFileSync } from "node:child_process";
import { appendFileSync } from "node:fs";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const BOT_AUTHORS = new Set([
  "red-hat-konflux[bot]",
  "insights-inventory-bot[bot]",
]);
const UPDATE_TYPES = new Set(["patch", "minor", "digest"]);
const PASSING_STATES = new Set(["SUCCESS", "NEUTRAL", "SKIPPED"]);
const DEPENDENCY_FILES = new Set([
  "pyproject.toml", "uv.lock", "Dockerfile", "Dockerfile.upstream",
  "dev.dockerfile", "librdkafka",
]);

export function parseUpdateTypes(body) {
  const lines = (body || "").split(/\r?\n/);
  const cells = line => line.trim().split("|").slice(1, -1).map(column => column.trim());
  // Renovate omits the Type column for some managers (e.g. submodules).
  const header = lines.findIndex(line =>
    /^\|\s*Package\s*\|(?:\s*Type\s*\|)?\s*Update\s*\|\s*Change\s*\|$/i.test(line.trim()),
  );
  if (header < 0) return null;
  const columns = cells(lines[header]);
  const separator = cells(lines[header + 1] || "");
  if (separator.length !== columns.length || !separator.every(cell => /^:?-+:?$/.test(cell))) return null;
  const updateColumn = columns.findIndex(column => column.toLowerCase() === "update");
  const types = [];
  for (const line of lines.slice(header + 2)) {
    if (!line.trim().startsWith("|")) break;
    if (!line.trim().endsWith("|")) return null;
    const row = cells(line);
    if (row.length !== columns.length) return null;
    types.push(row[updateColumn].toLowerCase());
  }
  return types.length ? types : null;
}

export function isEligibleUpdateTypes(types) {
  return Array.isArray(types) && types.length > 0 && types.every(type => UPDATE_TYPES.has(type));
}

export function isAllowedFileChange(file) {
  return file.status === "modified" && (
    DEPENDENCY_FILES.has(file.filename) ||
    /^\.github\/workflows\/[^/]+\.ya?ml$/.test(file.filename) ||
    /^\.tekton\/.+\.ya?ml$/.test(file.filename)
  );
}

// Input is gh pr checks --required --json name,state. In JSON mode the CLI
// exit status is not sufficient to decide whether the checks passed.
export function evaluateRequiredChecks(checks) {
  if (!Array.isArray(checks) || checks.length === 0) {
    return { ok: false, reason: "no required checks reported; approval blocked" };
  }
  const blocking = checks.filter(check => !PASSING_STATES.has(check.state));
  return blocking.length
    ? { ok: false, reason: `required checks not satisfied: ${blocking.map(check => `${check.name} (${check.state})`).join(", ")}` }
    : { ok: true, reason: `${checks.length} required checks satisfied` };
}

function result(action, reason) {
  return { action, reason };
}

export function decide(pr) {
  if (pr.state !== "open" || pr.draft || pr.baseRefName !== "master") {
    return result("skip", "PR must be open, non-draft, and target master");
  }
  if (pr.authorLogin !== "red-hat-konflux[bot]" || pr.headRepoFullName !== pr.repository) {
    return result("skip", "PR must be created by Konflux in this repository");
  }
  if (pr.headSha !== pr.expectedHeadSha) {
    return result("skip", "head changed since the PR event; wait for the new run");
  }
  if (!pr.labels.includes("auto-approve")) return result("skip", "missing auto-approve label");
  if (pr.mergeable === false) return result("skip", "merge conflicts");
  if (!isEligibleUpdateTypes(pr.updateTypes)) return result("skip", "missing or ineligible update types");
  if (!pr.files.length || !pr.files.every(isAllowedFileChange)) {
    return result("skip", "changes extend beyond allowed dependency files");
  }
  if (!pr.metadataComplete || !pr.commitAuthors.length || !pr.commitAuthors.every(author => BOT_AUTHORS.has(author))) {
    // Strengthen the action's name/email fallback with actual GitHub logins.
    return result("skip", "incomplete metadata or commits outside the allowed bot accounts");
  }
  const latestReviews = new Map();
  for (const review of pr.reviews) {
    if (["APPROVED", "CHANGES_REQUESTED", "DISMISSED"].includes(review.state)) {
      latestReviews.set(review.user?.login || review.id, review);
    }
  }
  const reviews = [...latestReviews.values()];
  if (reviews.some(review => review.state === "CHANGES_REQUESTED")) {
    return result("skip", "outstanding change request");
  }
  if (reviews.some(review => review.state === "APPROVED" && review.commit_id === pr.headSha)) {
    return result("skip", "already approved at this head");
  }
  const checks = evaluateRequiredChecks(pr.requiredChecks);
  return result(checks.ok ? "eligible" : "wait", checks.reason);
}

// Inject the clock and inspection for tests; no waiting occurs in tests.
export async function waitForEligibility({ inspect, timeoutMs = 0, intervalMs = 120000, now = Date.now, sleep = delay, log = console.log }) {
  const deadline = now() + timeoutMs;
  while (true) {
    const decision = await inspect();
    if (decision.action !== "wait") return decision;
    const remaining = deadline - now();
    if (remaining <= 0) return result("skip", `required-check wait expired: ${decision.reason}`);
    log(decision.reason);
    await sleep(Math.min(intervalMs, remaining));
  }
}

export function makeReader(repository, number, gh = args => execFileSync("gh", args, {
  encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], timeout: 60000, maxBuffer: 8 * 1024 * 1024,
})) {
  const path = `repos/${repository}/pulls/${number}`;
  return {
    pr: () => JSON.parse(gh(["api", path])),
    list: resource => JSON.parse(gh(["api", "--paginate", "--slurp", `${path}/${resource}?per_page=100`])).flat(),
    checks: () => {
      try {
        return JSON.parse(gh(["pr", "checks", String(number), "--repo", repository, "--required", "--json", "name,state"]));
      } catch (error) {
        // Required checks may not have reported yet immediately after a push.
        if (/no (required )?checks reported|no commit found on the pull request/i.test(String(error.stderr))) return [];
        throw error; // Permission, network, or parsing failures never approve.
      }
    },
  };
}

export async function evaluatePullRequest({ reader, repository, expectedHeadSha, timeoutMs = 0, intervalMs, now, sleep, log }) {
  const loadFacts = () => ({
    files: reader.list("files"),
    commits: reader.list("commits"),
    reviews: reader.list("reviews"),
  });
  let facts = loadFacts();
  const inspect = () => {
    const pr = reader.pr();
    const snapshot = {
      state: pr.state, draft: pr.draft, baseRefName: pr.base.ref,
      authorLogin: pr.user.login, headRepoFullName: pr.head.repo?.full_name,
      headSha: pr.head.sha, expectedHeadSha, repository, mergeable: pr.mergeable,
      labels: pr.labels.map(label => label.name), updateTypes: parseUpdateTypes(pr.body),
      files: facts.files, reviews: facts.reviews,
      commitAuthors: facts.commits.map(commit => commit.author?.login),
      metadataComplete: facts.files.length === pr.changed_files &&
        facts.commits.length === pr.commits && facts.commits.at(-1)?.sha === expectedHeadSha,
      requiredChecks: [],
    };
    const policy = decide(snapshot);
    if (policy.action === "skip") return policy;
    return decide({ ...snapshot, requiredChecks: reader.checks() });
  };
  const decision = await waitForEligibility({ inspect, timeoutMs, intervalMs, now, sleep, log });
  if (decision.action !== "eligible") return decision;
  // Refresh commit/file/review metadata after the bounded wait. The workflow
  // repeats this gate in the approval job immediately before the action.
  facts = loadFacts();
  const final = inspect();
  return final.action === "wait" ? result("skip", final.reason) : final;
}

function seconds(value, fallback, minimum) {
  const parsed = Number(value ?? fallback);
  if (!Number.isFinite(parsed) || parsed < minimum) throw new Error("invalid check wait configuration");
  return parsed * 1000;
}

async function main() {
  const repository = process.env.GITHUB_REPOSITORY;
  const number = process.env.PR_NUMBER;
  const sha = process.env.PR_HEAD_SHA;
  if (!/^[\w.-]+\/[\w.-]+$/.test(repository || "") || !/^\d+$/.test(number || "") || !/^[a-f0-9]{40,64}$/.test(sha || "")) {
    throw new Error("GITHUB_REPOSITORY, PR_NUMBER, and PR_HEAD_SHA must identify the PR event");
  }
  // Always start closed; errors leave the Marketplace approval step disabled.
  if (process.env.GITHUB_OUTPUT) appendFileSync(process.env.GITHUB_OUTPUT, "eligible=false\n");
  const outcome = await evaluatePullRequest({
    reader: makeReader(repository, number), repository, expectedHeadSha: sha,
    timeoutMs: seconds(process.env.WAIT_TIMEOUT_SECONDS, 0, 0),
    intervalMs: seconds(process.env.CHECK_INTERVAL_SECONDS, 120, 1),
  });
  const mode = process.env.APPROVE_MODE === "approve" ? "approval action enabled" : "dry run; approval action disabled";
  const summary = `PR #${number}: ${outcome.action} — ${outcome.reason} (${mode})`;
  console.log(summary);
  if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, `${summary}\n`);
  if (process.env.GITHUB_OUTPUT && outcome.action === "eligible") {
    appendFileSync(process.env.GITHUB_OUTPUT, "eligible=true\n");
  }
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  main().catch(error => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
