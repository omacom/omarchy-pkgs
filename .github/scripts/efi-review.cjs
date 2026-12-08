// Report the `efi-review` commit status on open pull request heads using the
// same approval rule the EFI signing service enforces after merge: any PR
// touching an EFI-signed recipe needs an active APPROVED review on exact
// pr.head.sha from a non-author maintainer in release/efi-policy.json
// (matched by numeric user ID), with no unresolved CHANGES_REQUESTED from any
// listed maintainer.
//
// Because GitHub stores commit statuses per SHA rather than per PR, every
// evaluation locks on the target SHA and combines all open PRs at that SHA so
// an approved PR cannot overwrite a failing PR sharing the same commit.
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

function requireSha(value) {
  const s = String(value ?? '');
  if (!HEX40.test(s)) throw new Error(`Not a 40-char commit SHA: ${value}`);
  return s;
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
  const headSha = requireSha(pr.head?.sha);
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

function combineDecisions(entries) {
  const active = entries.filter(e => !e.decision.skip);
  if (!active.length) return { skip: true, reason: 'No open PRs at this SHA' };
  const failures = active.filter(e => e.decision.state !== 'success');
  if (failures.length) {
    const first = failures[0];
    const desc = active.length > 1
      ? truncate(`#${first.number}: ${first.decision.description}`)
      : first.decision.description;
    return { state: 'failure', description: desc };
  }
  return active[0].decision;
}

async function resolveTargetShas({ github, context, number }) {
  const shas = new Set();
  if (number !== undefined && String(number).trim() !== '') {
    const { data: pr } = await github.rest.pulls.get({ ...context.repo, pull_number: prNumber(number) });
    const action = context.payload?.action;
    if (pr.state === 'open' || action === 'closed') {
      shas.add(requireSha(pr.head?.sha));
    }
    const before = context.payload?.before;
    if (action === 'synchronize' && HEX40.test(String(before || '')) && !/^0+$/.test(before)) {
      shas.add(before);
    }
    return [...shas];
  }
  const run = context.payload?.workflow_run;
  if (!run) throw new Error('Missing PR number and workflow_run payload');
  return [requireSha(run.head_sha)];
}

async function evaluatePull({ github, context, pullNumber, expectedSha, policy }) {
  const { data: pr } = await github.rest.pulls.get({ ...context.repo, pull_number: pullNumber });
  if (pr.state !== 'open' || pr.head?.sha !== expectedSha) {
    return { skip: true, reason: 'PR is not open at target SHA' };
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
  return decide({ pr, files, reviews, policy });
}

module.exports = async function efiReview({ github, context, core, sha, policy = loadPolicy() }) {
  const targetSha = requireSha(sha);
  const openPulls = await github.paginate(github.rest.pulls.list, {
    ...context.repo,
    state: 'open',
    per_page: 100,
  });
  const matching = openPulls.filter(pr => pr.head?.sha === targetSha);
  if (!matching.length) {
    core.info(`${targetSha.slice(0, 7)}: skipped (no open PR at this SHA)`);
    return { skip: true, reason: 'No open PRs at this SHA' };
  }

  const entries = [];
  for (const pr of matching) {
    const decision = await evaluatePull({ github, context, pullNumber: pr.number, expectedSha: targetSha, policy });
    entries.push({ number: pr.number, decision });
  }
  const combined = combineDecisions(entries);
  if (combined.skip) {
    core.info(`${targetSha.slice(0, 7)}: skipped (${combined.reason})`);
    return combined;
  }

  core.info(`${targetSha.slice(0, 7)} (${matching.map(p => `#${p.number}`).join(', ')}): ${combined.state} — ${combined.description}`);
  await github.rest.repos.createCommitStatus({
    ...context.repo,
    sha: targetSha,
    state: combined.state,
    context: STATUS_CONTEXT,
    description: combined.description,
    target_url: `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`,
  });
  return combined;
};

module.exports.decide = decide;
module.exports.combineDecisions = combineDecisions;
module.exports.loadPolicy = loadPolicy;
module.exports.touchesEfiPackage = touchesEfiPackage;
module.exports.resolveTargetShas = resolveTargetShas;
module.exports.STATUS_CONTEXT = STATUS_CONTEXT;
