const BUILD = '.github/workflows/build-pr.yml';
const TESTS = '.github/workflows/test.yml';
const SHADOWED = '.github/workflows/check-shadowed.yml';
const WORKFLOWS = [BUILD, TESTS, SHADOWED];
const COMPARE_LIMIT = 300;

const touchesGitHub = file => [file.filename, file.previous_filename]
  .some(name => typeof name === 'string' && (name === '.github' || name.startsWith('.github/')));

// pullRequest/action/since default to the pull_request_target event.
async function approve({ github, context, core, vouchStatus,
  pullRequest = context.payload.pull_request, action = context.payload.action, since,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)), attempts = 36 }) {
  // Missing/failed vouch lookups must not become approval. Denouncements
  // remain absolute, just as they are in the package build gate.
  if (!['unknown', 'bot', 'collaborator', 'vouched'].includes(vouchStatus)) {
    throw new Error(`Cannot approve workflows: vouch status is ${vouchStatus || 'missing'}.`);
  }

  const expected = pullRequest;
  if (vouchStatus === 'unknown' && (['synchronize', 'reopened'].includes(action) ||
      (action === 'labeled' && context.payload.label?.name !== 'build-approved'))) {
    core.info(`Skipping workflow approval on ${action} for PR #${expected.number} (unknown).`);
    return;
  }

  const eventTime = Date.parse(since ?? expected.updated_at);
  if (!Number.isFinite(eventTime)) throw new Error('Missing PR event timestamp.');
  const approved = new Set();

  const stillApproved = async () => {
    const { data: pr } = await github.rest.pulls.get({
      ...context.repo, pull_number: expected.number,
    });
    return pr.state === 'open' && pr.head.sha === expected.head.sha &&
      Boolean(pr.base?.ref) && pr.base.ref === expected.base?.ref &&
      pr.labels.some(label => label.name === 'build-approved') ? pr : null;
  };

  for (let attempt = 0; attempt < attempts; attempt++) {
    if (attempt) await sleep(5000);
    const pr = await stillApproved();
    if (!pr) {
      core.info('PR closed, head or base changed, or build-approved removed; stopping.');
      return;
    }
    if (attempt === 0) {
      const { data: diff } = await github.rest.repos.compareCommitsWithBasehead({
        ...context.repo, basehead: `${pr.base.ref}...${expected.head.sha}`,
      });
      const files = diff.files;
      if (!Array.isArray(files) || files.length >= COMPARE_LIMIT ||
          typeof pr.changed_files !== 'number' || pr.changed_files > files.length) {
        core.info(`Skipping workflow approval for PR #${expected.number}: file list incomplete (${Array.isArray(files) ? files.length : 'missing'}/${pr.changed_files ?? 'unknown'}); approve held workflows or rerun any completed build manually after reviewing the diff.`);
        return;
      }
      if (files.some(touchesGitHub)) {
        core.info(`Skipping workflow approval for PR #${expected.number}: changes files under .github/; approve held workflows or rerun any completed build manually after reviewing the diff.`);
        return;
      }
    }

    const all = await github.paginate(github.rest.actions.listWorkflowRunsForRepo, {
      ...context.repo, event: 'pull_request', head_sha: expected.head.sha, per_page: 100,
    });
    const runs = all.filter(run =>
      run.event === 'pull_request' && run.head_sha === expected.head.sha &&
      run.head_repository?.id === expected.head.repo.id && run.head_branch === expected.head.ref &&
      WORKFLOWS.includes(run.path) &&
      // Fork runs awaiting approval often have no pull_requests entries.
      (!run.pull_requests?.length || run.pull_requests.some(pr => pr.number === expected.number))
    ).sort((a, b) => a.id - b.id);

    // Keep only the newest run per workflow: an older held run from a closed
    // or superseded event must not be resurrected to cancel the current one.
    const latest = new Map();
    for (const run of runs) latest.set(run.path, run);

    const ready = WORKFLOWS.every(path => {
      const run = latest.get(path);
      if (run && (action === 'labeled' || Date.parse(run.created_at) >= eventTime)) return true;
      return action === 'labeled' && path === SHADOWED && attempt >= 2;
    });
    if (!ready) continue;

    const pending = [...latest.values()]
      .filter(run => run.conclusion === 'action_required' && !approved.has(run.id))
      .sort((a, b) => a.id - b.id);
    if (pending.length) {
      const run = pending[0];
      // Recheck after the API reads, immediately before exercising write access.
      if (!await stillApproved()) return;
      await github.rest.actions.approveWorkflowRun({ ...context.repo, run_id: run.id });
      approved.add(run.id);
      core.info(`Approved ${run.path} run ${run.id} for PR #${expected.number}.`);
      if (pending.length > 1) continue;
    }

    // For an unheld PR (e.g. returning unvouched or newly vouched author),
    // build-pr.yml already ran on opened/synchronize/reopened and stopped at
    // "Awaiting build approval". Rerun it once build-approved is applied.
    const build = latest.get(BUILD);
    if (action === 'labeled' && build && !approved.has(build.id) &&
        (build.status !== 'completed' || build.conclusion === 'success')) {
      const jobs = await github.paginate(github.rest.actions.listJobsForWorkflowRun, {
        ...context.repo, run_id: build.id, filter: 'latest', per_page: 100,
      });
      if (build.status !== 'completed') {
        // Gate already passed and started planning/building: nothing to rerun.
        if (jobs.some(job => job.name === 'changes' && job.conclusion !== 'skipped')) return;
        continue;
      }
      if (jobs.some(job => job.name === 'Awaiting build approval') && !jobs.some(job => job.name === 'result')) {
        if (!await stillApproved()) return;
        await github.rest.actions.reRunWorkflow({ ...context.repo, run_id: build.id });
        core.info(`Reran ${BUILD} run ${build.id} for PR #${expected.number}.`);
      }
    }
    return;
  }
  throw new Error('Timed out waiting for PR workflows. Remove and reapply build-approved to retry.');
}

// Clear build-approved after synchronize or reopened for authors who are not
// collaborators, bots, or vouched, unless the label was reapplied afterward.
async function resetBuildApproval({ github, context, core, vouchStatus }) {
  const pr = context.payload.pull_request;
  if (['bot', 'collaborator', 'vouched'].includes(vouchStatus)) {
    core.info(`Author ${pr.user.login} is trusted (${vouchStatus}); keeping build-approved.`);
    return;
  }
  const eventTime = Date.parse(pr.updated_at);
  if (vouchStatus === 'unknown' && Number.isFinite(eventTime)) {
    try {
      const events = await github.paginate(github.rest.issues.listEvents, {
        ...context.repo, issue_number: pr.number, per_page: 100,
      });
      let sawReopened = false;
      let fresh = false;
      for (const e of events) {
        const at = Date.parse(e.created_at);
        if (context.payload.action === 'reopened' && e.event === 'reopened' && at >= eventTime) {
          sawReopened = true;
          fresh = false;
        } else if (e.event === 'labeled' && e.label?.name === 'build-approved' &&
          (at > eventTime || (sawReopened && at >= eventTime))) {
          fresh = true;
        }
      }
      if (fresh) {
        core.info(`build-approved was reapplied after ${context.payload.action} on #${pr.number}; keeping.`);
        return;
      }
    } catch (error) {
      core.info(`Could not read label events for #${pr.number} (${error?.status ?? error?.message ?? 'error'}); clearing build-approved.`);
    }
  }
  // GitHub has no conditional label delete; keeping reset in its own
  // concurrency group prevents labeled events from evicting a pending reset,
  // and any reapply during this narrow window fails closed (reapply to retry).
  try {
    await github.rest.issues.removeLabel({
      ...context.repo, issue_number: pr.number, name: 'build-approved',
    });
    core.info(`Cleared build-approved on #${pr.number} (${vouchStatus}) after ${context.payload.action}.`);
  } catch (error) {
    if (error?.status !== 404) throw error;
    core.info(`build-approved already absent on #${pr.number}.`);
  }
}

// Decide whether an unknown author's PR run carries a valid build-approved
// label. Kept in this default-branch script so held runs pick up gate updates
// from master instead of relying on inline workflow YAML snapshots.
async function isBuildApproved({ github, context, vouchStatus }) {
  const action = context.payload.action;
  if (vouchStatus !== 'unknown' || !(
      (action === 'labeled' && context.payload.label?.name === 'build-approved') ||
      ['opened', 'synchronize', 'reopened'].includes(action))) {
    return false;
  }
  const expected = context.payload.pull_request;
  const { data: pr } = await github.rest.pulls.get({
    ...context.repo, pull_number: expected.number,
  });
  const since = Date.parse(expected.updated_at);
  if (pr.state !== 'open' || pr.head.sha !== expected.head.sha ||
      !pr.labels.some(label => label.name === 'build-approved') ||
      !Number.isFinite(since)) {
    return false;
  }
  const events = await github.paginate(github.rest.issues.listEvents, {
    ...context.repo, issue_number: expected.number, per_page: 100,
  });
  let sawReopened = false;
  let approved = action === 'labeled';
  for (const e of events) {
    const at = Date.parse(e.created_at);
    if (e.event === 'reopened' && at >= since) {
      sawReopened = true;
      approved = false;
    } else if (e.event === 'labeled' && e.label?.name === 'build-approved' &&
        (at > since || ((action === 'labeled' || (action === 'reopened' && sawReopened)) && at >= since))) {
      approved = true;
    }
  }
  return approved;
}

module.exports = approve;
module.exports.resetBuildApproval = resetBuildApproval;
module.exports.isBuildApproved = isBuildApproved;
