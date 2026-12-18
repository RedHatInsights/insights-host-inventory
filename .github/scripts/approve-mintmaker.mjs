#!/usr/bin/env node
// Approves eligible MintMaker (Renovate) pull requests once the
// GitHub-designated required checks for the current commit are satisfied.
//
// Policy (driven by .github/workflows/approve-mintmaker.yaml and the
// "auto-approve" label rules in renovate.json):
//   - The PR targets master, is open, is not a draft, and was created in
//     this repository (not a fork) by red-hat-konflux[bot].
//   - Every commit is authored by red-hat-konflux[bot] or
//     insights-inventory-bot[bot], verified through GitHub account
//     identities. Author name/email fallbacks are deliberately not trusted.
//   - The PR carries the "auto-approve" eligibility label, which Renovate
//     only adds to approved update types (minor, patch, digest).
//   - Every row of the Renovate update table is a patch, minor, or digest
//     update. Major updates never qualify, including inside groups.
//   - Every changed file is a known dependency-managed file. In particular,
//     .gitmodules and application source changes never qualify.
//   - Only GitHub-designated required checks gate approval. Optional checks
//     are ignored entirely, even when they fail. A missing, pending,
//     failed, or unverifiable required-check set blocks approval
//     (fail closed).
//   - Approvals are bound to the exact evaluated commit.
//
// The script never checks out or executes pull request code.

import { appendFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const PR_AUTHOR = "red-hat-konflux[bot]";
const COMMIT_AUTHORS = new Set([
  "red-hat-konflux[bot]",
  "insights-inventory-bot[bot]",
]);
const ELIGIBILITY_LABEL = "auto-approve";
const BASE_BRANCH = "master";
const ALLOWED_UPDATE_TYPES = new Set(["patch", "minor", "digest"]);
const PASSING_CONCLUSIONS = new Set(["SUCCESS", "NEUTRAL", "SKIPPED"]);

const EXACT_ALLOWED_FILES = new Set([
  "pyproject.toml",
  "uv.lock",
  "Dockerfile",
  "Dockerfile.upstream",
  "dev.dockerfile",
  // git submodule pointer, updated by Renovate digest updates
  "librdkafka",
]);
const PREFIX_ALLOWED_FILES = [".github/workflows/", ".tekton/"];

// ---------------------------------------------------------------------------
// Pure policy functions (unit tested in approve-mintmaker.test.mjs)
// ---------------------------------------------------------------------------

/**
 * Parse the update types from a Renovate PR body.
 *
 * The body contains a markdown table with the header
 * `| Package | Type | Update | Change |`; the "Update" column holds the
 * update type of each included update.
 *
 * Returns an array of lower-case update types, or null when the table is
 * missing, malformed, or empty (fail closed).
 */
export function parseUpdateTypes(body) {
  if (!body) {
    return null;
  }
  const lines = body.split(/\r?\n/);
  const headerIndex = lines.findIndex((line) =>
    /^\|\s*Package\s*\|\s*Type\s*\|\s*Update\s*\|\s*Change\s*\|$/i.test(
      line.trim(),
    ),
  );
  if (headerIndex === -1 || headerIndex + 2 > lines.length - 1) {
    return null;
  }
  const types = [];
  // headerIndex + 1 is the |---|---| separator row.
  for (let i = headerIndex + 2; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line.startsWith("|")) {
      break;
    }
    const columns = line.split("|").slice(1, -1).map((column) => column.trim());
    if (columns.length < 3) {
      return null;
    }
    types.push(columns[2].toLowerCase());
  }
  return types.length > 0 ? types : null;
}

/**
 * True when every update type in the parsed table is eligible for
 * auto-approval. Major, pin, replacement, and unknown types disqualify.
 */
export function isEligibleUpdateTypes(updateTypes) {
  return (
    Array.isArray(updateTypes) &&
    updateTypes.length > 0 &&
    updateTypes.every((type) => ALLOWED_UPDATE_TYPES.has(type))
  );
}

/**
 * True when a single PR file entry is an allowed dependency-managed change.
 * Only modified files qualify: additions, removals, and renames do not.
 */
export function isAllowedFileChange(file) {
  return (
    file.status === "modified" &&
    (EXACT_ALLOWED_FILES.has(file.filename) ||
      PREFIX_ALLOWED_FILES.some((prefix) => file.filename.startsWith(prefix)))
  );
}

/**
 * Normalize a statusCheckRollup context (CheckRun or StatusContext) into
 * {name, required, passing, state}.
 *
 * Required checks pass when GitHub would let the PR merge with respect to
 * that check: a completed CheckRun with SUCCESS, NEUTRAL, or SKIPPED
 * conclusion, or a StatusContext in the SUCCESS state.
 */
export function normalizeContext(context) {
  if (context.__typename === "CheckRun") {
    return {
      name: context.name,
      required: context.isRequired === true,
      passing:
        context.status === "COMPLETED" &&
        PASSING_CONCLUSIONS.has(context.conclusion),
      state: `${context.status}${context.conclusion ? `/${context.conclusion}` : ""}`,
    };
  }
  if (context.__typename === "StatusContext") {
    return {
      name: context.context,
      required: context.isRequired === true,
      passing: context.state === "SUCCESS",
      state: context.state,
    };
  }
  return null;
}

/**
 * Evaluate the GitHub-designated required checks.
 *
 * Optional checks are ignored entirely. Zero reported required checks is
 * treated as a failure: the evaluation cannot verify the required-check
 * set, so approval is blocked (fail closed).
 */
export function evaluateRequiredChecks(contexts) {
  const normalized = contexts
    .map(normalizeContext)
    .filter((context) => context !== null && context.required);
  if (normalized.length === 0) {
    return {
      ok: false,
      requiredCount: 0,
      reason: "no required checks reported (fail closed)",
    };
  }
  const blocking = normalized.filter((context) => !context.passing);
  if (blocking.length > 0) {
    return {
      ok: false,
      requiredCount: normalized.length,
      reason: `required checks not satisfied: ${blocking
        .map((context) => `${context.name} (${context.state})`)
        .join(", ")}`,
    };
  }
  return { ok: true, requiredCount: normalized.length };
}

/**
 * Decide what to do with one pull request.
 *
 * `pr` is a normalized object:
 *   { number, state, draft, authorLogin, headRepoFullName, headSha,
 *     mergeable, labels, files, commitAuthors, updateTypes,
 *     checkContexts, reviews }
 * where `reviews` is a list of { state, commitId }.
 *
 * Returns { action: "approve" | "skip", reason }.
 */
export function decide(pr) {
  if (pr.state !== "open") {
    return skip("not open");
  }
  if (pr.draft) {
    return skip("draft");
  }
  if (pr.authorLogin !== PR_AUTHOR) {
    return skip(`author ${pr.authorLogin} is not ${PR_AUTHOR}`);
  }
  if (pr.headRepoFullName !== pr.repository) {
    return skip("head repository is a fork or differs from the target repository");
  }
  if (!pr.labels.includes(ELIGIBILITY_LABEL)) {
    return skip(`missing "${ELIGIBILITY_LABEL}" label`);
  }
  if (pr.mergeable === false) {
    return skip("merge conflicts");
  }
  if (!isEligibleUpdateTypes(pr.updateTypes)) {
    return skip("update table missing or contains ineligible update types");
  }
  if (pr.files.length === 0 || !pr.files.every(isAllowedFileChange)) {
    return skip("changes extend beyond allowed dependency files");
  }
  if (
    pr.commitAuthors.length === 0 ||
    !pr.commitAuthors.every((author) => COMMIT_AUTHORS.has(author))
  ) {
    return skip("commits authored by an account outside the allowed bots");
  }
  if (pr.reviews.some((review) => review.state === "CHANGES_REQUESTED")) {
    return skip("an outstanding change-request review exists");
  }
  if (
    pr.reviews.some(
      (review) => review.state === "APPROVED" && review.commitId === pr.headSha,
    )
  ) {
    return skip("already approved at the evaluated commit");
  }
  const checks = evaluateRequiredChecks(pr.checkContexts);
  if (!checks.ok) {
    return skip(checks.reason);
  }
  return { action: "approve", reason: `required checks satisfied (${checks.requiredCount})` };
}

function skip(reason) {
  return { action: "skip", reason };
}

// ---------------------------------------------------------------------------
// GitHub API access
// ---------------------------------------------------------------------------

const API_URL = "https://api.github.com";

const ROLLUP_QUERY = `
  query($id: ID!, $endCursor: String) {
    node(id: $id) {
      ... on PullRequest {
        headRefOid
        commits(last: 1) {
          nodes {
            commit {
              statusCheckRollup(first: 100, after: $endCursor) {
                contexts {
                  __typename
                  ... on CheckRun {
                    name
                    status
                    conclusion
                    isRequired(pullRequestId: $id)
                  }
                  ... on StatusContext {
                    context
                    state
                    isRequired(pullRequestId: $id)
                  }
                }
                pageInfo { hasNextPage endCursor }
              }
            }
          }
        }
      }
    }
  }
`;

function makeClient(token) {
  const headers = {
    Authorization: `Bearer ${token}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "Content-Type": "application/json",
  };

  async function rest(path, method = "GET", body) {
    const response = await fetch(`${API_URL}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) {
      const text = await response.text();
      throw new Error(`${method} ${path} failed: ${response.status} ${text}`);
    }
    return response.status === 204 ? undefined : response.json();
  }

  async function restPaginate(path) {
    const results = [];
    let page = 1;
    while (true) {
      const separator = path.includes("?") ? "&" : "?";
      const batch = await rest(`${path}${separator}per_page=100&page=${page}`);
      results.push(...batch);
      if (batch.length < 100) {
        break;
      }
      page++;
    }
    return results;
  }

  async function graphql(query, variables) {
    const response = await fetch(`${API_URL}/graphql`, {
      method: "POST",
      headers,
      body: JSON.stringify({ query, variables }),
    });
    const payload = await response.json();
    if (payload.errors) {
      throw new Error(
        `GraphQL query failed: ${payload.errors.map((error) => error.message).join("; ")}`,
      );
    }
    return payload.data;
  }

  /**
   * Fetch the statusCheckRollup for a PR's current head commit, including
   * the required-ness of each context as evaluated by GitHub against this
   * specific pull request.
   */
  async function fetchRollup(nodeId) {
    let endCursor = null;
    const contexts = [];
    let headRefOid = null;
    while (true) {
      const data = await graphql(ROLLUP_QUERY, { id: nodeId, endCursor });
      const pullRequest = data.node;
      if (!pullRequest) {
        throw new Error("pull request node not found");
      }
      headRefOid = pullRequest.headRefOid;
      const commit = pullRequest.commits.nodes[0]?.commit;
      if (!commit) {
        throw new Error("no commit found on the pull request");
      }
      contexts.push(...commit.statusCheckRollup.contexts);
      const pageInfo = commit.statusCheckRollup.pageInfo;
      if (!pageInfo.hasNextPage) {
        break;
      }
      endCursor = pageInfo.endCursor;
    }
    return { headRefOid, contexts };
  }

  return { rest, restPaginate, fetchRollup };
}

// ---------------------------------------------------------------------------
// Orchestration
// ---------------------------------------------------------------------------

async function evaluatePullRequest({ client, repository, pr, dryRun, log }) {
  const { data: details } = { data: pr };
  const nodeId = details.node_id;
  const rollup = await client.fetchRollup(nodeId);

  const [files, commits, reviews] = await Promise.all([
    client.restPaginate(`/repos/${repository}/pulls/${pr.number}/files`),
    client.restPaginate(`/repos/${repository}/pulls/${pr.number}/commits`),
    client.restPaginate(`/repos/${repository}/pulls/${pr.number}/reviews`),
  ]);

  const decision = decide({
    number: pr.number,
    state: pr.state,
    draft: pr.draft,
    authorLogin: pr.user?.login ?? "",
    headRepoFullName: pr.head?.repo?.full_name ?? null,
    headSha: rollup.headRefOid,
    mergeable: pr.mergeable,
    repository,
    labels: pr.labels.map((label) => label.name),
    files,
    commitAuthors: commits.map((commit) => commit.author?.login ?? null),
    updateTypes: parseUpdateTypes(pr.body),
    checkContexts: rollup.contexts,
    reviews: reviews.map((review) => ({
      state: review.state,
      commitId: review.commit_id,
    })),
  });

  if (decision.action === "skip") {
    return decision;
  }

  // Re-fetch the PR and approve only when the head commit is still the one
  // that was evaluated, so an approval can never attach to an untested
  // newer commit.
  const current = await client.rest(`/repos/${repository}/pulls/${pr.number}`);
  if (
    current.state !== "open" ||
    current.draft ||
    current.head.sha !== rollup.headRefOid
  ) {
    return skip("pull request changed while it was being evaluated");
  }

  if (dryRun) {
    return { action: "dry-run", reason: decision.reason };
  }

  await client.rest(`/repos/${repository}/pulls/${pr.number}/reviews`, "POST", {
    commit_id: rollup.headRefOid,
    event: "APPROVE",
    body:
      "Automatically approved: eligible MintMaker dependency update; " +
      `GitHub-required checks satisfied for commit ${rollup.headRefOid.slice(0, 10)}.`,
  });
  return { action: "approve", reason: decision.reason };
}

async function main() {
  const token = process.env.GITHUB_TOKEN || process.env.GH_TOKEN;
  const repository = process.env.GITHUB_REPOSITORY;
  const dryRun = process.env.APPROVE_MODE !== "approve";
  if (!token || !repository) {
    throw new Error("GITHUB_TOKEN and GITHUB_REPOSITORY must be set");
  }
  const client = makeClient(token);
  const log = (message) => process.stdout.write(`${message}\n`);

  log(`Mode: ${dryRun ? "DRY RUN (no approvals are submitted)" : "APPROVE"}`);

  const pullRequests = await client.restPaginate(
    `/repos/${repository}/pulls?state=open&base=${BASE_BRANCH}`,
  );
  const candidates = pullRequests.filter(
    (pr) => pr.user?.login === PR_AUTHOR,
  );
  log(
    `Found ${candidates.length} open ${PR_AUTHOR} pull request(s) targeting ${BASE_BRANCH}`,
  );

  const summaryRows = [];
  for (const pr of candidates) {
    let outcome;
    try {
      outcome = await evaluatePullRequest({
        client,
        repository,
        pr,
        dryRun,
        log,
      });
    } catch (error) {
      outcome = { action: "skip", reason: `evaluation error: ${error.message}` };
    }
    log(`#${pr.number}: ${outcome.action} — ${outcome.reason}`);
    summaryRows.push(`| #${pr.number} | ${outcome.action} | ${outcome.reason} |`);
  }

  const summaryPath = process.env.GITHUB_STEP_SUMMARY;
  if (summaryPath && summaryRows.length > 0) {
    appendFileSync(
      summaryPath,
      [
        "## MintMaker auto-approval decisions",
        "",
        `Mode: ${dryRun ? "dry run" : "approve"}`,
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
  main().catch((error) => {
    process.stderr.write(`${error.stack ?? error}\n`);
    process.exit(1);
  });
}
