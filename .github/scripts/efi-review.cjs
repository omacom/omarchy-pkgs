// Report the `efi-review` commit status on open pull request heads using the
// same approval rule the EFI signing service enforces after merge: any PR
// touching an EFI-signed recipe needs an active APPROVED review on exact
// pr.head.sha from a non-author maintainer in release/efi-policy.json
// (matched by numeric user ID), with no unresolved CHANGES_REQUESTED from any
// listed maintainer.
const { readFileSync } = require('node:fs');
const { join } = require('node:path');

const PACKAGES = 'pkgbuilds/';
const COMPARE_LIMIT = 300;
const STATUS_CONTEXT = 'efi-review';
const MAX_DESCRIPTION = 140;
const HEX40 = /^[0-9a-f]{40}$/i;
const DEFAULT_POLICY_PATH = join(__dirname, '../../release/efi-policy.json');

function loadPolicy(policyPath = DEFAULT_POLICY_PATH) {
  const raw = JSON.parse(readFileSync(policyPath, 'utf8'));
  if (!Array.isArray(raw.packages) || !raw.packages.length || !raw.packages.every(p => typeof p === 'string' && p.length > 0)) {
    throw new Error(`Invalid packages list in ${policyPath}`);
  }
  if (!Array.isArray(raw.reviewers) || !raw.reviewers.length || !raw.reviewers.every(r => Number.isSafeInteger(r?.id) && r.id > 0 && typeof r.login === 'string' && r.login.length > 0)) {
    throw new Error(`Invalid reviewers list in ${policyPath}`);
  }
  return raw;
}

function prNumber(value) {
  const s = String(value ?? '');
  if (!/^[1-9][0-9]*$/.test(s)) throw new Error(`Not a PR number: ${value}`);
  return Number(s);
}

function truncate(text) {
  return text.length <= MAX_DESCRIPTION ? text : `${text.slice(0, MAX_DESCRIPTION - 3)}...`;
}

function formatMentions(logins) {
  const tags = logins.map(l => `@${l}`);
  if (tags.length <= 1) return tags[0] || 'an EFI maintainer';
  if (tags.length === 2) return `${tags[0]} or ${tags[1]}`;
  return `${tags.slice(0, -1).join(', ')}, or ${tags[tags.length - 1]}`;
}

function touchesEfiPackage(files, packageSet) {
  for (const file of files) {
    for (const name of [file.filename, file.previous_filename]) {
      if (name && name.startsWith(PACKAGES) && packageSet.has(name.slice(PACKAGES.length).split('/')[0])) {
        return true;
      }
    }
  }
  return false;
}

function isTruncated(pr, files) {
  return files.length >= COMPARE_LIMIT || (typeof pr.changed_files === 'number' && pr.changed_files > files.length);
}

function latestReviewerStates(reviews, idToLogin) {
  const byReviewer = new Map();
  for (const r of reviews) {
    const id = r?.user?.id;
    if (!id || !idToLogin.has(id)) continue;
    if (r.state === 'APPROVED' || r.state === 'CHANGES_REQUESTED') {
      byReviewer.set(id, { state: r.state, commit: r.commit_id || '', login: idToLogin.get(id) });
    }
  }
  return byReviewer;
}

function decide({ pr, files, reviews, policy }) {
  if (pr.state !== 'open') {
    return { skip: true, reason: 'PR is not open' };
  }
  const headSha = String(pr.head?.sha || '');
  if (!HEX40.test(headSha)) {
    throw new Error(`PR #${pr.number} has invalid head SHA: ${headSha}`);
  }
  const authorId = pr.user?.id;
  if (!Number.isSafeInteger(authorId) || authorId <= 0) {
    return { state: 'failure', description: 'PR author ID is missing; cannot verify non-author EFI approval' };
  }

  const packageSet = new Set(policy.packages);
  if (!isTruncated(pr, files) && !touchesEfiPackage(files, packageSet)) {
    return { state: 'success', description: 'No EFI-signed recipes changed' };
  }

  const idToLogin = new Map(policy.reviewers.map(r => [r.id, r.login]));
  const byReviewer = latestReviewerStates(reviews, idToLogin);
  const shortSha = headSha.slice(0, 7);

  for (const st of byReviewer.values()) {
    if (st.state === 'CHANGES_REQUESTED') {
      return { state: 'failure', description: truncate(`Changes requested by @${st.login} — resolve before merging`) };
    }
  }

  let staleApprover = null;
  for (const [id, st] of byReviewer.entries()) {
    if (st.state !== 'APPROVED' || id === authorId) continue;
    if (st.commit === headSha) {
      return { state: 'success', description: truncate(`Approved on ${shortSha} by @${st.login}`) };
    }
    staleApprover = st.login;
  }

  const eligible = policy.reviewers.filter(r => r.id !== authorId).map(r => r.login);
  const who = formatMentions(eligible);
  const msg = staleApprover
    ? `Approval by @${staleApprover} is stale; needs review on ${shortSha} from ${who}`
    : `Needs approving review on ${shortSha} from ${who}`;
  return { state: 'failure', description: truncate(msg) };
}

async function resolvePullNumbers({ github, context, number }) {
  if (number !== undefined && String(number).trim() !== '') {
    return [prNumber(number)];
  }
  const run = context.payload?.workflow_run;
  if (!run) throw new Error('Missing PR number and workflow_run payload');

  const nums = new Set();
  for (const pr of run.pull_requests || []) {
    if (Number.isSafeInteger(pr?.number) && pr.number > 0) nums.add(pr.number);
  }
  const headOwner = run.head_repository?.owner?.login;
  const headBranch = run.head_branch;
  if (headOwner && headBranch) {
    const listed = await github.paginate(github.rest.pulls.list, {
      ...context.repo,
      state: 'open',
      head: `${headOwner}:${headBranch}`,
      per_page: 100,
    });
    for (const pr of listed) {
      if (Number.isSafeInteger(pr?.number) && pr.number > 0) nums.add(pr.number);
    }
  }
  return [...nums];
}

async function evaluateOne({ github, context, core, pullNumber, policy }) {
  const { data: pr } = await github.rest.pulls.get({ ...context.repo, pull_number: pullNumber });
  if (pr.state !== 'open') {
    core.info(`#${pr.number}: skipped (${pr.state})`);
    return { skip: true, reason: 'PR is not open' };
  }
  const { data: diff } = await github.rest.repos.compareCommitsWithBasehead({
    ...context.repo,
    basehead: `${pr.base.ref}...${pr.head.sha}`,
  });
  const files = diff.files || [];
  const packageSet = new Set(policy.packages);
  const needsReviews = isTruncated(pr, files) || touchesEfiPackage(files, packageSet);
  const reviews = needsReviews
    ? await github.paginate(github.rest.pulls.listReviews, { ...context.repo, pull_number: pr.number, per_page: 100 })
    : [];

  const decision = decide({ pr, files, reviews, policy });
  core.info(`#${pr.number} (${pr.head.sha.slice(0, 7)}): ${decision.state} — ${decision.description}`);
  await github.rest.repos.createCommitStatus({
    ...context.repo,
    sha: pr.head.sha,
    state: decision.state,
    context: STATUS_CONTEXT,
    description: decision.description,
    target_url: `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`,
  });
  return decision;
}

module.exports = async function efiReview({ github, context, core, number, policy = loadPolicy() }) {
  const numbers = await resolvePullNumbers({ github, context, number });
  if (!numbers.length) {
    core.info('No open pull request matched this workflow_run; nothing to update');
    return [];
  }
  const results = [];
  for (const pullNumber of numbers) {
    results.push(await evaluateOne({ github, context, core, pullNumber, policy }));
  }
  return results;
};

module.exports.decide = decide;
module.exports.loadPolicy = loadPolicy;
module.exports.touchesEfiPackage = touchesEfiPackage;
module.exports.resolvePullNumbers = resolvePullNumbers;
module.exports.STATUS_CONTEXT = STATUS_CONTEXT;
