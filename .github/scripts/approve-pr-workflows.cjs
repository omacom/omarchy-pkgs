const BUILD = '.github/workflows/build-pr.yml';
const TESTS = '.github/workflows/test.yml';
const SHADOWED = '.github/workflows/check-shadowed.yml';
const WORKFLOWS = [BUILD, TESTS, SHADOWED];

// pullRequest/action/since default to the pull_request_target event. The
// sync workflows pass them explicitly: GitHub creates no pull_request_target
// run for a GITHUB_TOKEN push, so they release their own pushes' held runs.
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
  let precedingBuild;
  let fallbackBuild;
  let settleUntil;

  const stillApproved = async () => {
    const { data: pr } = await github.rest.pulls.get({
      ...context.repo, pull_number: expected.number,
    });
    return pr.state === 'open' && pr.head.sha === expected.head.sha &&
      pr.labels.some(label => label.name === 'build-approved');
  };

  // The label and PR-run events arrive independently. Wait for the build
  // belonging to this event, rather than returning after approving an older
  // run and leaving the new label-triggered run stuck behind GitHub's gate.
  for (let attempt = 0; attempt < attempts; attempt++) {
    if (attempt) await sleep(5000);
    if (!await stillApproved()) {
      core.info('PR closed, head changed, or build-approved removed; stopping.');
      return;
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

    const newestBuild = runs.findLast(run => run.path === BUILD);
    const freshBuild = Boolean(newestBuild && Date.parse(newestBuild.created_at) >= eventTime);
    // First-time fork PRs hold opened/synchronize runs without creating a new
    // labeled run. Wait briefly for a label-triggered build before releasing
    // the held build, then keep polling briefly for any late label run.
    const buildReady = freshBuild || (
      action === 'labeled' && attempt >= 2 && newestBuild &&
      (newestBuild.conclusion === 'action_required' || approved.has(newestBuild.id))
    );
    const othersReady = [TESTS, SHADOWED].every(path =>
      runs.some(run => run.path === path &&
        (action === 'labeled' || Date.parse(run.created_at) >= eventTime)) ||
      (action === 'labeled' && path === SHADOWED && attempt >= 2)
    );
    if (!buildReady || !othersReady) continue;

    if (freshBuild && fallbackBuild) {
      precedingBuild = fallbackBuild;
      fallbackBuild = undefined;
    }
    if (precedingBuild) {
      const { data: run } = await github.rest.actions.getWorkflowRun({
        ...context.repo, run_id: precedingBuild,
      });
      // Approve older builds first, and let them acquire concurrency before
      // releasing a newer build. Otherwise an older queued run could start
      // last and cancel the label-triggered build that carries approval.
      if (!['in_progress', 'completed'].includes(run.status) || run.conclusion === 'action_required') continue;
      precedingBuild = undefined;
    }

    const pending = runs.filter(run => run.conclusion === 'action_required' && !approved.has(run.id) &&
      // If the newest build already runs (e.g. a maintainer approved it),
      // don't resurrect an obsolete hold that could cancel that newer run.
      (run.path !== BUILD || run.id === newestBuild.id || newestBuild.conclusion === 'action_required'));
    if (!pending.length) {
      if (freshBuild) return;
      settleUntil ??= Math.min(attempt + 2, attempts - 1);
      if (attempt >= settleUntil) return;
      continue;
    }
    const run = pending[0];
    // Recheck after the API reads, immediately before exercising write access.
    if (!await stillApproved()) return;
    await github.rest.actions.approveWorkflowRun({ ...context.repo, run_id: run.id });
    approved.add(run.id);
    core.info(`Approved ${run.path} run ${run.id} for PR #${expected.number}.`);
    // Only a newer held build needs this one to take the concurrency slot
    // first. A lone build may sit pending behind an in-flight build of an
    // older commit (sync branches queue rather than cancel); waiting for it
    // to start would time out before the tests run was released.
    if (run.path === BUILD && pending.some(other => other.path === BUILD && other.id > run.id)) {
      precedingBuild = run.id;
    } else if (run.path === BUILD && !freshBuild) {
      fallbackBuild = run.id;
    }
    if (pending.length === 1 && (freshBuild || attempt === attempts - 1)) return;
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
