const BUILD = '.github/workflows/build-pr.yml';
const TESTS = '.github/workflows/test.yml';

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
  if (vouchStatus === 'unknown' && ['synchronize', 'reopened'].includes(action)) {
    core.info(`Skipping workflow approval on ${action} for PR #${expected.number} (unknown).`);
    return;
  }
  const unrelatedUnknownLabel = vouchStatus === 'unknown' && action === 'labeled' &&
    context.payload.label?.name !== 'build-approved';

  const eventTime = Date.parse(since ?? expected.updated_at);
  if (!Number.isFinite(eventTime)) throw new Error('Missing PR event timestamp.');
  const approved = new Set();
  let precedingBuild;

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
      [BUILD, TESTS].includes(run.path) &&
      // Fork runs awaiting approval often have no pull_requests entries.
      (!run.pull_requests?.length || run.pull_requests.some(pr => pr.number === expected.number))
    ).sort((a, b) => a.id - b.id);

    const newestBuild = runs.findLast(run => run.path === BUILD);
    if (!newestBuild || !(Date.parse(newestBuild.created_at) >= eventTime) ||
        !runs.some(run => run.path === TESTS &&
          (action === 'labeled' || Date.parse(run.created_at) >= eventTime))) continue;

    let authBuildId = 0;
    if (unrelatedUnknownLabel) {
      // Allow an unrelated label on a held fork PR only when the newest
      // started prior build on this exact head SHA is already authorized
      // (passed `result` or running non-skipped `changes`) and no reopen
      // followed it.
      const prior = runs.filter(run =>
        run.path === BUILD && run.id < newestBuild.id &&
        !['queued', 'pending'].includes(run.status) && run.conclusion !== 'action_required'
      ).reverse();
      let authRun;
      let waitingGate = false;
      for (const prev of prior) {
        const jobs = await github.paginate(github.rest.actions.listJobsForWorkflowRun, {
          ...context.repo, run_id: prev.id, per_page: 100,
        });
        if (!jobs.length && prev.conclusion === 'cancelled') continue;
        if (prev.status !== 'completed') {
          const gateDone = jobs.some(job => job.name === 'gate' && job.status === 'completed');
          const hasOutcome = jobs.some(job => ['changes', 'result', 'Awaiting build approval'].includes(job.name));
          if (!gateDone || !hasOutcome) { waitingGate = true; break; }
          if (jobs.some(job => job.name === 'changes' && job.conclusion !== 'skipped' && job.conclusion !== 'cancelled')) {
            authRun = prev;
          }
        } else if (prev.conclusion === 'success' && jobs.some(job => job.name === 'result' && job.conclusion === 'success')) {
          authRun = prev;
        }
        break;
      }
      if (waitingGate) continue;
      if (authRun) {
        const runAt = Date.parse(authRun.created_at);
        const events = await github.paginate(github.rest.issues.listEvents, {
          ...context.repo, issue_number: expected.number, per_page: 100,
        });
        let invalidated = !Number.isFinite(runAt);
        for (const e of events) {
          const at = Date.parse(e.created_at);
          if (e.event === 'reopened' && at >= runAt) invalidated = true;
          else if (e.event === 'labeled' && e.label?.name === 'build-approved' && at >= runAt) invalidated = false;
        }
        if (invalidated) authRun = undefined;
        else if (authRun.status !== 'completed' && events.some(e =>
          e.event === 'labeled' && e.label?.name === 'build-approved' &&
          Date.parse(e.created_at) > runAt)) continue;
      }
      if (!authRun) {
        if (runs.some(run => run.path === BUILD && run.id < newestBuild.id &&
            ['queued', 'pending'].includes(run.status))) continue;
        core.info(`Skipping unrelated-label approval for PR #${expected.number} (unknown): no authorized prior build on ${expected.head.sha}.`);
        return;
      }
      authBuildId = authRun.id;
    }

    if (precedingBuild) {
      const { data: run } = await github.rest.actions.getWorkflowRun({
        ...context.repo, run_id: precedingBuild,
      });
      // Approve older builds first, and let them acquire concurrency before
      // releasing a newer build. Otherwise an older queued run could start
      // last and cancel the label-triggered build that carries approval.
      const settled = ['in_progress', 'completed'];
      if (vouchStatus !== 'unknown' || unrelatedUnknownLabel || Date.parse(run.created_at) < eventTime) {
        settled.push('pending');
      }
      if (!settled.includes(run.status) || run.conclusion === 'action_required') continue;
      precedingBuild = undefined;
    }

    const pending = runs.filter(run => run.conclusion === 'action_required' && !approved.has(run.id) &&
      // If the newest build already runs (e.g. a maintainer approved it),
      // don't resurrect an obsolete hold that could cancel that newer run.
      // For an unrelated label on an unknown author's PR, never resurrect
      // holds older than the authorized build either.
      (run.path !== BUILD || (run.id >= authBuildId &&
        (run.id === newestBuild.id || newestBuild.conclusion === 'action_required'))));
    if (!pending.length) return;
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
    }
    if (pending.length === 1) return;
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

module.exports = approve;
module.exports.resetBuildApproval = resetBuildApproval;
