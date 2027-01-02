const assert = require('node:assert/strict');
const { readdirSync, readFileSync, symlinkSync, writeFileSync, mkdirSync, mkdtempSync, rmSync } = require('node:fs');
const { join } = require('node:path');
const { tmpdir } = require('node:os');
const { test } = require('node:test');
const { execFileSync, spawnSync } = require('node:child_process');
const approve = require('../.github/scripts/approve-pr-workflows.cjs');

const BUILD = '.github/workflows/build-pr.yml';
const TESTS = '.github/workflows/test.yml';
const SHADOWED = '.github/workflows/check-shadowed.yml';
const time = '2026-09-19T02:47:52Z';
const earlier = '2026-09-19T02:36:04Z';
const pr = {
  number: 390, state: 'open', updated_at: time, changed_files: 1,
  base: { ref: 'master' },
  head: { sha: 'reviewed-sha', ref: 'ghost', repo: { id: 42 } },
  labels: [{ name: 'build-approved' }],
};
const clone = value => structuredClone(value);
const run = (id, path, overrides = {}) => ({
  id, path, event: 'pull_request', head_sha: pr.head.sha,
  head_repository: { id: 42 }, head_branch: 'ghost', pull_requests: [],
  status: 'completed', conclusion: 'action_required', created_at: time,
  ...overrides,
});

function fixture(initial = [run(1, TESTS, { created_at: earlier }), run(2, SHADOWED, { created_at: earlier }), run(3, BUILD, { created_at: earlier })], options = {}) {
  const files = 'files' in options ? clone(options.files) : [{ filename: 'pkgbuilds/foo/PKGBUILD', status: 'modified' }];
  const prState = clone(pr);
  if ('changed_files' in options) prState.changed_files = options.changed_files;
  else prState.changed_files = Array.isArray(files) ? files.length : 1;
  const state = {
    pr: prState, files, runs: clone(initial), jobs: clone(options.jobs ?? {}),
    approved: [], reran: [], reads: 0, tick: 0,
  };
  const repo = { owner: 'omacom', repo: 'omarchy-pkgs' };
  const github = {
    rest: {
      pulls: { get: async args => {
        assert.deepEqual(args, { ...repo, pull_number: 390 });
        state.reads++;
        options.onRead?.(state);
        return { data: clone(state.pr) };
      } },
      repos: {
        compareCommitsWithBasehead: async args => {
          assert.deepEqual(args, { ...repo, basehead: `${state.pr.base.ref}...${pr.head.sha}` });
          if (options.failCompare) throw new Error('compare failed');
          return { data: { files: clone(state.files) } };
        },
      },
      actions: {
        listWorkflowRunsForRepo() {},
        listJobsForWorkflowRun() {},
        approveWorkflowRun: async args => {
          assert.deepEqual(args, { ...repo, run_id: args.run_id });
          options.onApprove?.(state, args.run_id);
          const current = state.runs.find(run => run.id === args.run_id);
          assert.equal(current.conclusion, 'action_required');
          state.approved.push(current.id);
          current.status = 'queued';
          current.conclusion = null;
        },
        reRunWorkflow: async args => {
          assert.deepEqual(args, { ...repo, run_id: args.run_id });
          options.onRerun?.(state, args.run_id);
          const current = state.runs.find(run => run.id === args.run_id);
          assert.equal(current.status, 'completed');
          state.reran.push(current.id);
          current.status = 'queued';
          current.conclusion = null;
        },
      },
    },
    paginate: async (method, args) => {
      if (method === github.rest.actions.listWorkflowRunsForRepo) {
        assert.deepEqual(args, { ...repo, event: 'pull_request', head_sha: pr.head.sha, per_page: 100 });
        return clone(state.runs).reverse(); // GitHub returns newest first.
      }
      if (method === github.rest.actions.listJobsForWorkflowRun) {
        assert.deepEqual(args, { ...repo, run_id: args.run_id, filter: 'latest', per_page: 100 });
        return clone(state.jobs[args.run_id] ?? []);
      }
      assert.fail('unexpected paginate method');
    },
  };
  const invoke = overrides => approve({
    github, context: { repo, payload: { action: 'labeled', label: { name: 'build-approved' }, pull_request: clone(pr) } },
    core: { info() {} }, vouchStatus: 'unknown', attempts: 6,
    sleep: async () => {
      state.tick++;
      for (const current of state.runs) {
        if (current.status === 'queued' && state.tick >= (options.queueUntil ?? 1)) current.status = 'in_progress';
      }
      options.onSleep?.(state);
    },
    ...overrides,
  });
  return { state, invoke, github };
}

test('an unvouched, labeled fork PR releases all required workflows', async () => {
  const { state, invoke } = fixture();
  await invoke();
  assert.deepEqual(state.approved, [1, 2, 3]);
});

test('a first-time fork PR with only held opened/synchronize runs approves build, tests, and check-shadowed', async () => {
  for (const [desc, initial, expected] of [
    ['build run newest', [
      run(1, TESTS, { created_at: earlier }),
      run(2, SHADOWED, { created_at: earlier }),
      run(3, BUILD, { created_at: earlier }),
    ], [1, 2, 3]],
    ['build run approved first', [
      run(1, BUILD, { created_at: earlier }),
      run(2, TESTS, { created_at: earlier }),
      run(3, SHADOWED, { created_at: earlier }),
    ], [1, 2, 3]],
  ]) {
    const { state, invoke } = fixture(initial);
    await invoke();
    assert.deepEqual(state.approved, expected, desc);
  }
});

test('reruns a build that completed at Awaiting build approval for unvouched or newly vouched authors', async () => {
  for (const vouchStatus of ['unknown', 'vouched', 'collaborator']) {
    const { state, invoke } = fixture([
      run(1, TESTS, { created_at: earlier, conclusion: 'success' }),
      run(2, SHADOWED, { created_at: earlier, conclusion: 'success' }),
      run(3, BUILD, { created_at: earlier, status: 'completed', conclusion: 'success' }),
    ], {
      jobs: { 3: [{ name: 'gate', conclusion: 'success' }, { name: 'Awaiting build approval', conclusion: 'success' }] },
    });
    await invoke({ vouchStatus });
    assert.deepEqual(state.approved, [], vouchStatus);
    assert.deepEqual(state.reran, [3], vouchStatus);
  }
});

test('waits for an in-flight gate to finish at Awaiting build approval before rerunning, but skips rerun when changes already started', async () => {
  const awaiting = fixture([
    run(1, TESTS, { created_at: earlier, conclusion: 'success' }),
    run(2, SHADOWED, { created_at: earlier, conclusion: 'success' }),
    run(3, BUILD, { created_at: earlier, status: 'in_progress', conclusion: null }),
  ], {
    jobs: { 3: [{ name: 'gate', status: 'in_progress', conclusion: null }] },
    onSleep(state) {
      if (state.tick === 2) {
        state.runs[2].status = 'completed';
        state.runs[2].conclusion = 'success';
        state.jobs[3] = [
          { name: 'gate', status: 'completed', conclusion: 'success' },
          { name: 'Awaiting build approval', status: 'completed', conclusion: 'success' },
        ];
      }
    },
  });
  await awaiting.invoke();
  assert.deepEqual(awaiting.state.approved, []);
  assert.deepEqual(awaiting.state.reran, [3]);

  const alreadyBuilding = fixture([
    run(1, TESTS, { created_at: earlier, conclusion: 'success' }),
    run(2, SHADOWED, { created_at: earlier, conclusion: 'success' }),
    run(3, BUILD, { created_at: earlier, status: 'in_progress', conclusion: null }),
  ], {
    jobs: { 3: [
      { name: 'gate', status: 'completed', conclusion: 'success' },
      { name: 'changes', status: 'in_progress', conclusion: null },
    ] },
  });
  await alreadyBuilding.invoke();
  assert.deepEqual(alreadyBuilding.state.approved, []);
  assert.deepEqual(alreadyBuilding.state.reran, []);
});

test('does not rerun builds that already reported result, failed, or had approval revoked', async () => {
  for (const [desc, overrides, jobs] of [
    ['completed result', { status: 'completed', conclusion: 'success' }, [{ name: 'gate', conclusion: 'success' }, { name: 'result', conclusion: 'success' }]],
    ['failed build', { status: 'completed', conclusion: 'failure' }, [{ name: 'gate', conclusion: 'success' }, { name: 'result', conclusion: 'failure' }]],
    ['cancelled build', { status: 'completed', conclusion: 'cancelled' }, [{ name: 'gate', conclusion: 'cancelled' }]],
  ]) {
    const { state, invoke } = fixture([
      run(1, TESTS, { created_at: earlier, conclusion: 'success' }),
      run(2, SHADOWED, { created_at: earlier, conclusion: 'success' }),
      run(3, BUILD, { created_at: earlier, ...overrides }),
    ], { jobs: { 3: jobs } });
    await invoke();
    assert.deepEqual(state.reran, [], desc);
  }

  const revoked = fixture([
    run(1, TESTS, { created_at: earlier, conclusion: 'success' }),
    run(2, SHADOWED, { created_at: earlier, conclusion: 'success' }),
    run(3, BUILD, { created_at: earlier, status: 'completed', conclusion: 'success' }),
  ], {
    jobs: { 3: [{ name: 'gate', conclusion: 'success' }, { name: 'Awaiting build approval', conclusion: 'success' }] },
    onRead(state) { if (state.reads === 2) state.pr.labels = []; },
  });
  await revoked.invoke();
  assert.deepEqual(revoked.state.reran, []);
});

test('approves only the three known workflows for this fork, branch, PR and SHA', async () => {
  const unrelated = [
    { path: '.github/workflows/publish.yml' }, { event: 'push' },
    { head_sha: 'other-sha' }, { head_repository: { id: 99 } },
    { head_branch: 'other-branch' }, { pull_requests: [{ number: 391 }] },
  ].map((overrides, i) => run(10 + i, BUILD, overrides));
  const { state, invoke } = fixture([run(1, TESTS), run(2, SHADOWED), run(3, BUILD), ...unrelated]);
  await invoke();
  assert.deepEqual(state.approved, [1, 2, 3]);
});

test('accepts a run explicitly associated with this PR', async () => {
  const { state, invoke } = fixture([
    run(1, TESTS), run(2, SHADOWED), run(3, BUILD, { pull_requests: [{ number: 390 }] }),
  ]);
  await invoke();
  assert.deepEqual(state.approved, [1, 2, 3]);
});

test('does not restart running or completed workflows', async () => {
  const { state, invoke } = fixture([
    run(1, TESTS, { conclusion: 'success' }),
    run(2, SHADOWED, { conclusion: 'success' }),
    run(3, BUILD, { status: 'in_progress', conclusion: null }),
  ], {
    jobs: { 3: [{ name: 'gate', conclusion: 'success' }, { name: 'changes', conclusion: 'success' }] },
  });
  await invoke();
  assert.deepEqual(state.approved, []);
  assert.deepEqual(state.reran, []);
});

test('an obsolete build hold cannot cancel a newer build or be resurrected alongside a newer hold', async () => {
  for (const current of [
    { status: 'queued', conclusion: null }, { status: 'in_progress', conclusion: null },
    { status: 'completed', conclusion: 'success' }, { status: 'completed', conclusion: 'failure' },
  ]) {
    const { state, invoke } = fixture([
      run(1, BUILD, { created_at: earlier }), run(2, TESTS), run(3, SHADOWED), run(4, BUILD, current),
    ], {
      jobs: { 4: [{ name: 'gate', conclusion: 'success' }, { name: 'changes', conclusion: 'success' }, { name: 'result', conclusion: 'success' }] },
    });
    await invoke();
    assert.deepEqual(state.approved, [2, 3]);
  }

  const twoHolds = fixture([
    run(1, BUILD, { created_at: earlier }), run(2, TESTS), run(3, SHADOWED), run(4, BUILD),
  ]);
  await twoHolds.invoke();
  assert.deepEqual(twoHolds.state.approved, [2, 3, 4]);
});

for (const status of ['denounced', '', undefined, 'unexpected']) {
  test(`vouch status ${String(status)} fails closed`, async () => {
    const { state, invoke } = fixture();
    await assert.rejects(invoke({ vouchStatus: status }), /Cannot approve workflows/);
    assert.deepEqual(state.approved, []);
  });
}

for (const status of ['bot', 'collaborator', 'vouched']) {
  test(`a labeled ${status} can also clear GitHub's approval gate`, async () => {
    const { state, invoke } = fixture();
    await invoke({ vouchStatus: status });
    assert.deepEqual(state.approved, [1, 2, 3]);
  });
}

for (const [name, change] of [
  ['removed label', pr => { pr.labels = []; }],
  ['changed head', pr => { pr.head.sha = 'new-sha'; }],
  ['changed base', pr => { pr.base.ref = 'other-branch'; }],
  ['closed PR', pr => { pr.state = 'closed'; }],
]) {
  test(`${name} stops approval, including changes immediately before a write`, async () => {
    for (const read of [1, 2]) {
      const { state, invoke } = fixture(undefined, { onRead(state) {
        if (state.reads === read) change(state.pr);
      } });
      await invoke();
      assert.deepEqual(state.approved, []);
    }
  });
}

test('revocation between approvals prevents releasing further workflows', async () => {
  const { state, invoke } = fixture(undefined, { onSleep(state) { state.pr.labels = []; } });
  await invoke();
  assert.deepEqual(state.approved, [1]);
});

test('delayed tests and check-shadowed workflows are also awaited', async () => {
  for (const [desc, initial, late] of [
    ['delayed tests', [run(2, SHADOWED), run(3, BUILD)], run(1, TESTS)],
    ['delayed check-shadowed', [run(1, TESTS), run(3, BUILD)], run(2, SHADOWED)],
  ]) {
    const { state, invoke } = fixture(initial, {
      onSleep(state) { if (state.tick === 2) state.runs.push(late); },
    });
    await invoke();
    assert.deepEqual(state.approved, [1, 2, 3], desc);
  }
});

test('a lone build left pending behind an older in-flight build does not hold back the tests', async () => {
  // Sync branches queue rather than cancel, so an approved build can stay
  // queued for hours. Only a newer held build needs to wait for it to start.
  const { state, invoke } = fixture([run(1, BUILD), run(2, TESTS), run(3, SHADOWED)], { queueUntil: Infinity });
  await invoke();
  assert.deepEqual(state.approved, [1, 2, 3]);
});

test('reopening a labeled PR waits for its new tests and check-shadowed for a vouched author, and skips unknown authors', async () => {
  const { state, invoke } = fixture([
    run(1, TESTS, { created_at: earlier, conclusion: 'success' }),
    run(2, SHADOWED, { created_at: earlier, conclusion: 'success' }),
    run(3, BUILD),
  ], {
    onSleep(state) {
      if (state.tick === 2) state.runs.push(run(4, TESTS), run(5, SHADOWED));
    },
  });
  await invoke({
    vouchStatus: 'vouched',
    context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' },
      payload: { action: 'reopened', pull_request: clone(pr) } },
  });
  assert.deepEqual(state.approved, [3, 4, 5]);

  for (const [desc, payload] of [
    ['synchronize', { action: 'synchronize', pull_request: clone(pr) }],
    ['reopened', { action: 'reopened', pull_request: clone(pr) }],
    ['unrelated label', { action: 'labeled', label: { name: 'needs-review' }, pull_request: clone(pr) }],
  ]) {
    const unknown = fixture([run(1, TESTS), run(2, SHADOWED), run(3, BUILD)]);
    await unknown.invoke({
      vouchStatus: 'unknown',
      context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' }, payload },
    });
    assert.deepEqual(unknown.state.approved, [], desc);
  }
});

test('missing current runs time out without approving stale builds', async () => {
  const missingBuild = fixture([run(1, TESTS), run(2, SHADOWED)]);
  await assert.rejects(missingBuild.invoke(), /Timed out/);
  assert.deepEqual(missingBuild.state.approved, []);

  const legacyLabeled = fixture([run(1, TESTS, { created_at: earlier }), run(2, BUILD)]);
  await legacyLabeled.invoke();
  assert.deepEqual(legacyLabeled.state.approved, [1, 2]);

  const missingShadowedOnSync = fixture([run(1, TESTS), run(2, BUILD)]);
  await assert.rejects(missingShadowedOnSync.invoke({
    vouchStatus: 'vouched',
    context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' },
      payload: { action: 'synchronize', pull_request: clone(pr) } },
  }), /Timed out/);
  assert.deepEqual(missingShadowedOnSync.state.approved, []);

  const staleSync = fixture([
    run(1, TESTS), run(2, SHADOWED), run(3, BUILD, { created_at: earlier }),
  ]);
  await assert.rejects(staleSync.invoke({
    vouchStatus: 'vouched',
    context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' },
      payload: { action: 'synchronize', pull_request: clone(pr) } },
  }), /Timed out/);
  assert.deepEqual(staleSync.state.approved, []);
});

test('API failure is reported rather than silently treated as approval', async () => {
  const { state, invoke } = fixture(undefined, { onApprove() { throw new Error('Forbidden'); } });
  await assert.rejects(invoke(), /Forbidden/);
  assert.deepEqual(state.approved, []);
});

test('skips workflow auto-approval when PR modifies .github files or diff is incomplete', async () => {
  const atLimit = Array.from({ length: 300 }, (_, i) => ({ filename: `pkgbuilds/pkg-${i}/PKGBUILD` }));
  for (const [desc, opts] of [
    ['workflow edit', { files: [{ filename: 'pkgbuilds/foo/PKGBUILD' }, { filename: '.github/workflows/test.yml' }] }],
    ['script edit', { files: [{ filename: '.github/scripts/approve-pr-workflows.cjs' }] }],
    ['vouched file edit', { files: [{ filename: '.github/VOUCHED.td' }] }],
    ['.github entry', { files: [{ filename: '.github' }] }],
    ['rename out of .github', { files: [{ filename: 'foo.yml', previous_filename: '.github/workflows/test.yml' }] }],
    ['compare limit reached', { files: atLimit, changed_files: 300 }],
    ['truncated file list', { files: [{ filename: 'pkgbuilds/foo/PKGBUILD' }], changed_files: 2 }],
    ['missing changed_files', { files: [{ filename: 'pkgbuilds/foo/PKGBUILD' }], changed_files: undefined }],
    ['missing files array', { files: undefined, changed_files: 1 }],
  ]) {
    const { state, invoke } = fixture(undefined, opts);
    await invoke();
    assert.deepEqual(state.approved, [], desc);
  }

  // Also skips rerunning a completed build-pr run when .github/ is touched.
  const rerun = fixture([
    run(1, TESTS, { created_at: earlier, conclusion: 'success' }),
    run(2, SHADOWED, { created_at: earlier, conclusion: 'success' }),
    run(3, BUILD, { created_at: earlier, status: 'completed', conclusion: 'success' }),
  ], {
    files: [{ filename: '.github/workflows/build-pr.yml' }],
    jobs: { 3: [{ name: 'gate', conclusion: 'success' }, { name: 'Awaiting build approval', conclusion: 'success' }] },
  });
  await rerun.invoke();
  assert.deepEqual(rerun.state.reran, []);

  // API error reading PR diff rejects without approving.
  const failed = fixture(undefined, { failCompare: true });
  await assert.rejects(failed.invoke(), /compare failed/);
  assert.deepEqual(failed.state.approved, []);

  // Paths outside .github/ (including similar prefixes) still approve.
  const clean = fixture(undefined, {
    files: [{ filename: 'pkgbuilds/foo/PKGBUILD' }, { filename: '.github-notes/README.md' }],
  });
  await clean.invoke();
  assert.deepEqual(clean.state.approved, [1, 2, 3]);
});

// Execute the actual build workflow's vouch/approval script and shell gate.
const workflow = readFileSync(join(__dirname, '../.github/workflows/build-pr.yml'), 'utf8');
const gateScript = workflow.match(/          case "\$STATUS" in[\s\S]*?          esac/)[0] + '\nprintf "%s" "$trusted"';

function parseWorkflowJobs(text) {
  const jobs = new Map();
  let current = null;
  for (const line of text.slice(text.indexOf("\njobs:\n") + 7).split("\n")) {
    if (line && !line.startsWith(" ") && !line.startsWith("#")) break;
    const header = line.match(/^  ([A-Za-z0-9_-]+):\s*$/);
    if (header) {
      current = { name: header[1], lines: [] };
      jobs.set(current.name, current);
    } else if (current && !/^\s*#/.test(line)) {
      current.lines.push(line);
    }
  }
  return new Map([...jobs].map(([name, { lines }]) => {
    const body = lines.join("\n");
    const needs = [];
    for (let i = 0; i < lines.length; i++) {
      const m = lines[i].match(/^    needs:\s*(.*)$/);
      if (!m) continue;
      const v = m[1].trim();
      if (v.startsWith("[")) needs.push(...v.slice(1, -1).split(",").map(s => s.trim()).filter(Boolean));
      else if (v) needs.push(v);
      else while (lines[i + 1]?.match(/^      -\s*(\S+)/)) needs.push(lines[++i].match(/^      -\s*(\S+)/)[1]);
    }
    const condition = body.match(/^    if:\s*(.+)$/m)?.[1].trim() ?? "";
    return [name, { name, body, needs, condition }];
  }));
}

test('no workflow or action uses mitchellh/vouch or setup-nu', () => {
  const scan = dir => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = join(dir, entry.name);
      if (entry.isDirectory()) scan(full);
      else if (/\.ya?ml$/.test(entry.name)) {
        const uses = readFileSync(full, 'utf8').split('\n').filter(l => /^\s*(?:-\s*)?uses:/.test(l)).join('\n');
        assert.doesNotMatch(uses, /mitchellh\/vouch|hustcer\/setup-nu/, full);
      }
    }
  };
  scan(join(__dirname, '../.github/workflows'));
  scan(join(__dirname, '../.github/actions'));
});

test('build-pr.yml runs gate before planning and package build jobs', () => {
  assert.match(workflow, /pull_request:\n    types: \[opened, synchronize, reopened\]\n/);
  const jobs = parseWorkflowJobs(workflow);
  const gate = jobs.get('gate');
  const changes = jobs.get('changes');
  const build = jobs.get('build');
  const result = jobs.get('result');

  assert.ok(gate && changes && build && result);
  assert.doesNotMatch(gate.body, /git\s+(?:fetch|checkout)\b|pkgbuilds\/|bin\/build-matrix|bin\/build\b|head\.sha \}\}|head\.ref \}\}|refs\/pull\//);
  assert.equal((gate.body.match(/actions\/checkout/g) || []).length, 1);
  assert.match(gate.body, /permissions:\n      contents: read\n      issues: read\n      pull-requests: read\n    outputs:\n/);
  assert.doesNotMatch(gate.body, /: write\b/);
  assert.match(gate.body, /ref: refs\/heads\/\$\{\{ github\.event\.repository\.default_branch \}\}\n          sparse-checkout: \.github\n          persist-credentials: false\n/);
  assert.deepEqual(changes.needs, ['gate']);
  assert.equal(changes.condition, "needs.gate.outputs.trusted == 'true'");
  assert.deepEqual(build.needs, ['changes']);
  assert.equal(build.condition, "needs.changes.outputs.count != '0'");
  assert.deepEqual([...result.needs].sort(), ['build', 'build-modules', 'changes', 'gate', 'simulate']);
  assert.equal(result.condition, 'always()');

  const behindGate = (name, seen = new Set()) => {
    const job = !seen.has(name) && jobs.get(name);
    if (!job) return false;
    if (/\b(?:always|failure)\s*\(/.test(job.condition)) return false;
    if (/\bcancelled\s*\(/.test(job.condition)) {
      return job.condition.includes("needs.gate.outputs.trusted == 'true'")
        && job.condition.includes("needs.changes.result == 'success'");
    }
    seen.add(name);
    return name === 'changes' || job.needs.some(dep => behindGate(dep, seen));
  };
  const checkoutOrPlan = /actions\/checkout|git\s+(?:fetch|checkout)\b|pkgbuilds\/|bin\/build-matrix|bin\/build\b/;
  for (const job of jobs.values()) {
    if (job.name !== 'gate' && checkoutOrPlan.test(job.body)) {
      assert.ok(behindGate(job.name), `${job.name} must run behind gate`);
    }
  }
});

test('build-pr.yml gate uses authorStatus and honors build-approved applied for or after the PR event', async () => {
  const vouchScript = workflow.match(/      - id: vouch\n(?:        [^\n]*\n)*?        with:\n          script: \|\n([\s\S]*?)(?=      - id: gate)/)[1]
    .split('\n').map(line => line.replace(/^            /, '')).join('\n');
  const execute = new (Object.getPrototypeOf(async function () {}).constructor)('github', 'context', 'core', 'require', vouchScript);
  const autoMerge = require('../.github/scripts/auto-merge-pr.cjs');
  const runVouch = async ({ login = 'stranger', action = 'labeled', label = { name: 'build-approved' }, current = pr, payloadPr = pr, permission, permError, pullError, events = [], eventsError } = {}) => {
    let pullReads = 0;
    const outputs = {};
    const repo = { owner: 'omacom', repo: 'omarchy-pkgs' };
    const github = {
      rest: {
        repos: { getCollaboratorPermissionLevel: async () => {
          if (permError) throw permError;
          if (permission === undefined) throw Object.assign(new Error('404'), { status: 404 });
          return { data: { permission } };
        } },
        pulls: { get: async () => { pullReads++; if (pullError) throw pullError; return { data: current }; } },
        issues: { listEvents() {} },
      },
      paginate: async (method, args) => {
        assert.equal(method, github.rest.issues.listEvents);
        assert.deepEqual(args, { ...repo, issue_number: payloadPr.number, per_page: 100 });
        if (eventsError) throw eventsError;
        return events;
      },
    };
    const fakeRequire = id => id === 'fs' ? { readFileSync: () => 'github:vic\n-github:mallory spam\n' }
      : id.includes('approve-pr-workflows') ? approve : autoMerge;
    const payload = { action, ...(label == null ? {} : { label }), pull_request: { ...payloadPr, user: { login }, labels: [] } };
    await execute(github, { repo: { owner: 'omacom', repo: 'omarchy-pkgs' }, payload },
      { setOutput: (k, v) => { outputs[k] = v; } }, fakeRequire);
    return { outputs, pullReads };
  };

  for (const [opts, status] of [
    [{ login: 'omarchy-pkgs-sync[bot]' }, 'bot'],
    [{ login: 'wes', permission: 'write' }, 'collaborator'],
    [{ login: 'vic' }, 'vouched'],
    [{ login: 'mallory' }, 'denounced'],
    [{ login: 'stranger', permError: Object.assign(new Error('422'), { status: 422 }) }, 'error'],
  ]) {
    const res = await runVouch(opts);
    assert.deepEqual(res.outputs, { status, approved: false }, status);
    assert.equal(res.pullReads, 0, status);
  }

  for (const [desc, current, approved] of [
    ['matching head and label', pr, true],
    ['missing label', { ...pr, labels: [] }, false],
    ['moved head sha', { ...pr, head: { ...pr.head, sha: 'new-sha' } }, false],
    ['closed PR', { ...pr, state: 'closed' }, false],
  ]) {
    const res = await runVouch({ current });
    assert.deepEqual(res.outputs, { status: 'unknown', approved }, desc);
    assert.equal(res.pullReads, 1, desc);
  }

  const newHead = { ...pr, head: { ...pr.head, sha: 'unreviewed-sha' } };
  const unrelated = await runVouch({
    action: 'labeled', label: { name: 'needs-review' }, payloadPr: newHead, current: newHead,
  });
  assert.deepEqual(unrelated.outputs, { status: 'unknown', approved: false }, 'unrelated label denies');
  assert.equal(unrelated.pullReads, 0, 'unrelated label skips PR lookup');

  const earlierPr = { ...pr, updated_at: earlier };
  const labelAtTime = { event: 'labeled', label: { name: 'build-approved' }, created_at: time };
  const labelEarlier = { event: 'labeled', label: { name: 'build-approved' }, created_at: earlier };
  const reopenedAtTime = { event: 'reopened', created_at: time };
  const reopenedEarlier = { event: 'reopened', created_at: earlier };

  for (const [desc, opts, approved] of [
    ['opened with build-approved applied afterward', { action: 'opened', label: null, payloadPr: earlierPr, events: [labelAtTime] }, true],
    ['synchronize with build-approved applied afterward', { action: 'synchronize', label: null, payloadPr: earlierPr, events: [labelAtTime] }, true],
    ['reopened with build-approved applied afterward', { action: 'reopened', label: null, payloadPr: earlierPr, events: [reopenedEarlier, labelAtTime] }, true],
    ['reopened with same-second build-approved after reopen', { action: 'reopened', label: null, events: [reopenedAtTime, labelAtTime] }, true],
    ['synchronize without build-approved event', { action: 'synchronize', label: null, events: [] }, false],
    ['opened without build-approved event', { action: 'opened', label: null, events: [] }, false],
    ['reopened without build-approved event', { action: 'reopened', label: null, events: [] }, false],
    ['synchronize with build-approved only before push', { action: 'synchronize', label: null, events: [labelEarlier] }, false],
    ['synchronize with same-second build-approved', { action: 'synchronize', label: null, events: [labelAtTime] }, false],
    ['opened with same-second build-approved', { action: 'opened', label: null, events: [labelAtTime] }, false],
    ['reopened with same-second build-approved before reopen', { action: 'reopened', label: null, events: [labelAtTime, reopenedAtTime] }, false],
    ['reopened with second reopen after build-approved', { action: 'reopened', label: null, events: [reopenedAtTime, labelAtTime, reopenedAtTime] }, false],
    ['synchronize invalidated by later reopen', { action: 'synchronize', label: null, payloadPr: earlierPr, events: [labelAtTime, reopenedAtTime] }, false],
    ['synchronize re-approved after later reopen', { action: 'synchronize', label: null, payloadPr: earlierPr, events: [labelAtTime, reopenedAtTime, labelAtTime] }, true],
    ['synchronize with moved head sha', { action: 'synchronize', label: null, payloadPr: earlierPr, current: newHead, events: [labelAtTime] }, false],
    ['synchronize with removed label', { action: 'synchronize', label: null, payloadPr: earlierPr, current: { ...pr, labels: [] }, events: [labelAtTime] }, false],
    ['synchronize on closed PR', { action: 'synchronize', label: null, payloadPr: earlierPr, current: { ...pr, state: 'closed' }, events: [labelAtTime] }, false],
    ['synchronize with missing updated_at', { action: 'synchronize', label: null, payloadPr: { ...pr, updated_at: '' }, events: [labelAtTime] }, false],
  ]) {
    const res = await runVouch(opts);
    assert.deepEqual(res.outputs, { status: 'unknown', approved }, desc);
    assert.equal(res.pullReads, 1, desc);
  }

  for (const action of ['opened', 'synchronize', 'reopened']) {
    const res = await runVouch({ login: 'mallory', action, label: null, payloadPr: earlierPr, events: [labelAtTime] });
    assert.deepEqual(res.outputs, { status: 'denounced', approved: false }, `denounced on ${action}`);
    assert.equal(res.pullReads, 0, `denounced skips PR lookup on ${action}`);
  }

  assert.deepEqual((await runVouch({ events: [
    labelAtTime,
    reopenedAtTime,
  ] })).outputs, { status: 'unknown', approved: false }, 'reopen after build-approved denies');
  assert.deepEqual((await runVouch({ events: [
    reopenedAtTime,
    labelAtTime,
  ] })).outputs, { status: 'unknown', approved: true }, 'same-second reopen then build-approved allows');

  await assert.rejects(runVouch({ pullError: Object.assign(new Error('503'), { status: 503 }) }), /503/);
  await assert.rejects(runVouch({ eventsError: Object.assign(new Error('503'), { status: 503 }) }), /503/);
});

test('the build gate permits a missing vouch only with approval, never a denouncement or lookup failure', () => {
  for (const [status, approved, expected] of [
    ['unknown', 'true', 'true'], ['unknown', 'false', 'false'], ['unknown', 'bogus', 'false'],
    ['denounced', 'true', 'false'], ['error', 'true', 'false'], ['', 'true', 'false'], ['unexpected', 'true', 'false'],
    ['vouched', 'false', 'true'], ['collaborator', 'false', 'true'],
    ['bot', 'false', 'true'], ['dispatch', 'false', 'true'],
  ]) {
    assert.equal(execFileSync('bash', ['-c', gateScript], {
      env: { ...process.env, STATUS: status, APPROVED: approved }, encoding: 'utf8',
    }), expected);
  }
});

// Exercise the actual reporting job, including its GitHub check name: a
// successful/skipped check called "result" would accidentally allow merging
// a PR whose build never ran. GitHub keeps a missing required check pending.
const resultJob = workflow.slice(workflow.indexOf('\n  result:\n'));
const resultName = resultJob.match(/^    name: (.+)$/m)[1];
const resultScript = resultJob.split(/^\s+(?:- )?run: \|\n/m)[1];
function report({
  trusted = 'false',
  vouch = 'unknown',
  empty = 'false',
  gate = 'success',
  changes = gate === 'success' && trusted === 'true' ? 'success' : 'skipped',
  build = 'skipped',
  buildModules = 'skipped',
  simulate = build === 'success' || buildModules === 'success' ? 'success' : 'skipped',
  simCount = build === 'success' ? '1' : '0',
} = {}) {
  const needs = {
    gate: { result: gate, outputs: { trusted, vouch_status: vouch } },
    changes: { result: changes, outputs: { empty } },
    build: { result: build },
    'build-modules': { result: buildModules },
    simulate: { result: simulate },
  };
  // The reporting expressions use &&, || and string equality, with the
  // same semantics in JavaScript and Actions for these string-only fixtures.
  const render = text => text.replace(/\$\{\{(.*?)\}\}/g, (_, expression) =>
    new Function('needs', `return (${expression})`)(needs));
  const directory = mkdtempSync(join(tmpdir(), 'build-approval-report-'));
  const summaryPath = join(directory, 'summary');
  try {
    const result = spawnSync('bash', ['-e', '-c', render(resultScript)], {
      env: { ...process.env, GITHUB_STEP_SUMMARY: summaryPath, SIMULATE_RESULT: simulate, SIM_COUNT: simCount, BUILD_MODULES_RESULT: buildModules }, encoding: 'utf8',
    });
    return { name: render(resultName), ...result,
      summary: result.stdout.includes('::notice::') ? readFileSync(summaryPath, 'utf8') : '' };
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

test('an unvouched PR waits without publishing a passing or failing required result', () => {
  const result = report();
  assert.equal(result.name, 'Awaiting build approval');
  assert.equal(result.status, 0);
  assert.match(result.stdout, /::notice::Awaiting maintainer build approval/);
  assert.doesNotMatch(result.stdout, /::error::/);
  assert.match(result.summary, /required \*\*result\*\* check remains pending/);
});

test('applying build-approved transitions the waiting PR to the required build result', () => {
  assert.notEqual(report().name, 'result');
  const approved = report({ trusted: 'true', build: 'success' });
  assert.equal(approved.name, 'result');
  assert.equal(approved.status, 0);
  const failed = report({ trusted: 'true', build: 'failure' });
  assert.equal(failed.name, 'result');
  assert.notEqual(failed.status, 0);
  const simFailed = report({ trusted: 'true', build: 'success', simulate: 'failure' });
  assert.equal(simFailed.name, 'result');
  assert.notEqual(simFailed.status, 0);
  const simSkipped = report({ trusted: 'true', build: 'skipped', simCount: '1', simulate: 'skipped' });
  assert.equal(simSkipped.name, 'result');
  assert.notEqual(simSkipped.status, 0);
});

test('trusted tooling-only PRs still satisfy the required result without a package build', () => {
  const result = report({ trusted: 'true', vouch: 'vouched' });
  assert.equal(result.name, 'result');
  assert.equal(result.status, 0);
  const dispatch = report({ trusted: 'true', vouch: '', build: 'success' });
  assert.equal(dispatch.name, 'result');
  assert.equal(dispatch.status, 0);
});

for (const [name, overrides] of [
  ['denounced author', { vouch: 'denounced' }],
  ['vouch lookup error', { vouch: 'error' }],
  ['failed trust lookup', { vouch: '', gate: 'failure' }],
  ['cancelled trust lookup', { vouch: '', gate: 'cancelled' }],
  ['missing trust result', { vouch: '' }],
  ['missing gate output', { trusted: '' }],
  ['failed planning', { trusted: 'true', changes: 'failure' }],
  ['cancelled planning', { trusted: 'true', changes: 'cancelled' }],
  ['unskipped planning on untrusted PR', { changes: 'success' }],
  ['empty PR', { trusted: 'true', empty: 'true' }],
  ['cancelled build', { trusted: 'true', build: 'cancelled' }],
  ['failed build-modules', { trusted: 'true', buildModules: 'failure' }],
]) {
  test(`${name} fails the required result instead of masquerading as pending approval`, () => {
    const result = report(overrides);
    assert.equal(result.name, 'result');
    assert.notEqual(result.status, 0);
    assert.doesNotMatch(result.stdout, /::notice::Awaiting maintainer build approval/);
  });
}

// A push to a sync branch must not cancel that PR's multi-hour build; any
// other PR still cancels its superseded build.
test('only same-repository sync branches queue behind an in-flight build', () => {
  const expression = workflow.match(/^  cancel-in-progress: \$\{\{(.*)\}\}$/m)[1];
  const cancels = (repo, ref) => new Function('github', 'startsWith', `return (${expression})`)(
    { repository: 'omacom/omarchy-pkgs', head_ref: ref,
      event: { pull_request: { head: { repo: { full_name: repo } } } } },
    (text, prefix) => text.startsWith(prefix));
  assert.equal(cancels('omacom/omarchy-pkgs', 'auto/sync-upstream'), false);
  assert.equal(cancels('omacom/omarchy-pkgs', 'auto/sync-upstream-ttfx'), false);
  assert.equal(cancels('omacom/omarchy-pkgs', 'auto/sync-rebuilds'), false);
  assert.equal(cancels('omacom/omarchy-pkgs', 'auto/track-branches-omarchy-dev-omarchy-settings-dev'), false);
  assert.equal(cancels('omacom/omarchy-pkgs', 'auto/sync-five-minute-omarchy-dev-omarchy-settings-dev'), false);
  assert.equal(cancels('omacom/omarchy-pkgs', 'ttfx/fix'), true);
  assert.equal(cancels('someone/omarchy-pkgs', 'auto/sync-upstream'), true);
  assert.equal(cancels(undefined, ''), true); // workflow_dispatch
});

// A scoped dispatch must not push to the shared branch: it would replace the
// other pending updates in the open sync PR with just the named packages.
const branchScript = join(__dirname, '../.github/scripts/sync-pr-branch.sh');
const branchFor = (...names) => Object.fromEntries(execFileSync(branchScript,
  ['auto/sync-upstream', ...names], { encoding: 'utf8' })
  .trim().split('\n').map(line => line.split(/=(.*)/s).slice(0, 2)));

test('scheduled runs keep the shared branch; scoped runs get their own', () => {
  assert.deepEqual(branchFor(), { branch: 'auto/sync-upstream', scope: '' });
  assert.deepEqual(branchFor('ttfx'), { branch: 'auto/sync-upstream-ttfx', scope: 'ttfx' });
  assert.deepEqual(branchFor('ttfx', 'strata', 'ttfx'),
    { branch: 'auto/sync-upstream-strata-ttfx', scope: 'strata ttfx' });
  assert.equal(branchFor('python-foo.bar').branch, 'auto/sync-upstream-python-foo-bar');
  const names = ['a-very-long-package-name-one', 'another-very-long-package-name-two'];
  const long = branchFor(...names, 'third');
  assert.ok(long.branch.length <= 'auto/sync-upstream-'.length + 60);
  assert.notEqual(long.branch, branchFor(...names).branch);
});

test('scoped branch names reject anything that is not a package name', () => {
  for (const name of ['../x', 'A', 'x y', 'a@{b', '-x', '.x', 'x;true']) {
    assert.equal(spawnSync(branchScript, ['auto/sync-upstream', name]).status, 1, name);
  }
});

// Every bot lane opens one PR per package through package-prs.yml. The sync
// App pushes and opens the PRs: a GITHUB_TOKEN push would wait for build
// approval. The merge App arms auto-merge, in a job of its own: a
// GITHUB_TOKEN merge would not start publish.yml.
test('every bot lane opens its PRs per package through package-prs.yml', () => {
  for (const file of ['sync-upstream.yml', 'sync-rebuilds.yml']) {
    const text = readFileSync(join(__dirname, '../.github/workflows', file), 'utf8');
    assert.match(text, /package-pr-groups\.sh (?:"\$PREFIX"|auto\/sync-rebuilds) "\$RUNNER_TEMP\/pins\.patch"/, file);
    assert.match(text, /uses: \.\/\.github\/workflows\/package-prs\.yml/, file);
    assert.match(text, /prefix: (?:\$\{\{ needs.sync.outputs.prefix \}\}|auto\/sync-rebuilds)\n/, file);
    assert.doesNotMatch(text, /PKGS_BOT_TOKEN/, file);
    assert.match(text, /\n      PKGS_MERGE_APP_KEY: \$\{\{ secrets\.PKGS_MERGE_APP_KEY \}\}\n/, file);
    // An environment secret is empty in a called workflow unless the caller
    // passes it by name, even though the called job names the environment.
    assert.match(text, /\n      PKGS_SYNC_APP_KEY: \$\{\{ secrets\.PKGS_SYNC_APP_KEY \}\}\n/, file);
    assert.doesNotMatch(text, /create-pull-request|build-approved|\n  approve:\n/, file);
    assert.doesNotMatch(text, /^ +(contents|pull-requests|actions): write$/m, file);
  }
  const prs = readFileSync(join(__dirname, '../.github/workflows/package-prs.yml'), 'utf8');
  assert.match(prs, /token: \$\{\{ steps\.app\.outputs\.token \}\}/);
  assert.match(prs, /\n      PKGS_SYNC_APP_KEY:\n        required: true\n/);
  assert.doesNotMatch(prs, /secrets\.GITHUB_TOKEN/);
  // Both jobs that push or close take the sync App's key from bot-sync, which
  // only master can use, and mint a token limited to contents and PRs.
  for (const job of ['pr', 'close-superseded']) {
    const body = prs.split(new RegExp(`\\n  ${job}:\\n`))[1].split(/\n  [a-z-]+:\n/)[0];
    assert.match(body, /\n    environment:\n      name: bot-sync\n      deployment: false\n/, job);
    assert.match(body, /uses: actions\/create-github-app-token@v\d+\.\d+\.\d+/, job);
    assert.match(body, /private-key: \$\{\{ secrets\.PKGS_SYNC_APP_KEY \}\}/, job);
    assert.match(body, /permission-contents: write\n +permission-pull-requests: write\n/, job);
  }
  // Every step that writes through the App takes the token minted in its own job.
  const step = name => {
    const start = prs.indexOf(`- name: ${name}\n`);
    assert.ok(start > 0, name);
    const end = prs.indexOf('\n      - name: ', start + 1);
    return prs.slice(start, end < 0 ? undefined : end);
  };
  assert.match(step('Hold an existing reviewed PR as a draft'), /\n +GH_TOKEN: \$\{\{ steps\.app\.outputs\.token \}\}\n/);
  assert.match(step('Open or update the PR'), /\n +token: \$\{\{ steps\.app\.outputs\.token \}\}\n/);
  assert.match(step('Close superseded PRs'), /\n +GH_TOKEN: \$\{\{ steps\.app\.outputs\.token \}\}\n/);
  // Recipes run only in the describe job, which can write nothing; the PR job
  // takes its text, or the caller's body when there is none.
  const job = name => prs.split(new RegExp(`\\n  ${name}:\\n`))[1].split(/\n  [a-z-]+:\n/)[0];
  const describe = job('describe');
  assert.match(describe, /\n    permissions:\n      contents: read\n/);
  assert.match(describe, /\n    continue-on-error: true\n/);
  assert.match(describe, /\n    timeout-minutes: \d+\n/);
  assert.match(describe, /timeout \d+ python3 helpers\/sync-pr-body\.py "\$\{args\[@\]\}" "\$\{names\[@\]\}"/);
  assert.doesNotMatch(describe, /secrets\.|create-github-app-token|environment:/);
  assert.doesNotMatch(job('pr'), /sync-pr-body\.py/);
  assert.doesNotMatch(job('close-superseded'), /sync-pr-body\.py/);
  // close-superseded judges the lane's own branches, which need every ref,
  // and never lists every open PR: GitHub fails that query at random.
  assert.match(job('close-superseded'), /\n          fetch-depth: 0\n/);
  assert.doesNotMatch(job('close-superseded'), /gh api graphql|gh pr list/);
  assert.match(prs, /\n      close-superseded:\n        description: .+?\n        type: boolean\n        default: true\n/);
  assert.match(job('close-superseded'), /^    if: \$\{\{ !cancelled\(\) && inputs\.close-superseded \}\}\n/);
  assert.match(job('pr'), /^    needs: describe\n    if: \$\{\{ !cancelled\(\) && inputs\.groups != '\[\]' \}\}\n/);
  const choose = step("Choose this PR's description");
  assert.match(choose, /printf '%s\\n' "\$FALLBACK" > "\$RUNNER_TEMP\/pr-body\.md"/);
  assert.match(choose, /FALLBACK: \$\{\{ inputs\.body \}\}/);
  assert.match(step('Fetch the PR descriptions'), /\n +continue-on-error: true\n/);
  // Only this run's describe artifact, and only after a clean download.
  assert.match(step('Fetch the PR descriptions'), /artifact-ids: \$\{\{ needs\.describe\.outputs\.artifact-id \}\}/);
  assert.match(step('Fetch the PR descriptions'), /\n +merge-multiple: true\n +path: \$\{\{ runner\.temp \}\}\/pr-descriptions\n/);
  assert.match(describe, /\n    outputs:\n      artifact-id: \$\{\{ steps\.upload\.outputs\.artifact-id \}\}\n/);
  assert.match(choose, /DOWNLOADED: \$\{\{ steps\.descriptions\.outcome == 'success' \}\}/);
  assert.match(choose, /if \[\[ \$DOWNLOADED == true && -s \$described \]\]; then/);
  // One group's failure, in git apply or the script, costs only its own description.
  assert.match(describe, /if ! \{ git apply [^\n]+ &&\n +timeout \d+ python3 helpers\/sync-pr-body\.py/);
  assert.match(describe, /git checkout -q -- pkgbuilds \|\| true\n +git clean -qfd -- pkgbuilds \|\| true/);
  assert.match(step('Open or update the PR'), /\n +body-path: \$\{\{ runner\.temp \}\}\/pr-body\.md\n/);
  assert.doesNotMatch(step('Open or update the PR'), /\n +body: /);
  // Both jobs key each PR the same way: the branch name with a newline, hashed.
  assert.match(describe, /key=\$\(printf '%s\\n' "\$branch" \| sha256sum \| cut -d' ' -f1\)/);
  assert.match(choose, /key=\$\(printf '%s\\n' "\$BRANCH" \| sha256sum \| cut -d' ' -f1\)/);
  // No PAT anywhere: the merge App arms auto-merge in the arm job, the only
  // job that holds its key. GitHub merges as whoever armed it.
  assert.doesNotMatch(prs, /PKGS_BOT_TOKEN/);
  assert.doesNotMatch(job('pr'), /gh pr merge|PKGS_MERGE_APP_KEY|bot-merge/);
  const arm = job('arm');
  assert.match(arm, /^    needs: pr\n    if: \$\{\{ !cancelled\(\) && inputs\.groups != '\[\]' \}\}\n/);
  assert.match(arm, /\n    environment:\n      name: bot-merge\n      deployment: false\n/);
  assert.match(arm, /private-key: \$\{\{ secrets\.PKGS_MERGE_APP_KEY \}\}/);
  assert.match(arm, /client-id: \$\{\{ vars\.PKGS_MERGE_APP_CLIENT_ID \}\}/);
  assert.match(arm, /permission-contents: read\n +permission-pull-requests: read\n/);
  assert.match(arm, /if: \$\{\{ steps\.plan\.outputs\.enable == 'true' \}\}\n[^\n]+create-github-app-token@[^\n]+\n[^\n]+\n[^\n]+\n[^\n]+\n +permission-contents: write\n +permission-pull-requests: write\n/);
  assert.doesNotMatch(arm, /PKGS_SYNC_APP_KEY|python3|git apply|download-artifact/);
  assert.match(arm, /ref: \$\{\{ github\.event\.repository\.default_branch \}\}/);
  assert.match(arm, /planArms\(/);
  assert.match(arm, /gh pr merge --auto "--\$method" --match-head-commit "\$sha" "\$number"/);
  assert.match(arm, /REPORT: \$\{\{ inputs\.report-package-failures \}\}/);
  // The PR jobs hand the arm job nothing: it finds and judges each PR itself.
  const uses = [...arm.matchAll(/uses: ([^@\s]+)@/g)].map(match => match[1]);
  assert.deepEqual(uses, ['actions/checkout', 'actions/create-github-app-token', 'actions/github-script',
    'actions/create-github-app-token', 'actions/upload-artifact']);
  assert.doesNotMatch(prs, /package-pr-arm|pull-request-head-sha/);
  assert.match(prs, /\n      PKGS_MERGE_APP_KEY:\n        required: true\n/);
  assert.match(prs, /fail-fast: false/);
  assert.match(prs, /draft: \$\{\{ matrix\.group\.review == true \}\}/);
  // A newer update to a reviewed PR re-drafts it first, and nothing is pushed if that fails.
  const hold = prs.indexOf('- name: Hold an existing reviewed PR as a draft');
  assert.ok(hold > 0 && hold < prs.indexOf('- name: Open or update the PR'), 'hold runs before the push');
  assert.match(prs, /id: hold\n +if: \$\{\{ steps\.apply\.outcome == 'success' && steps\.should_push\.outputs\.push == 'true' && matrix\.group\.review == true \}\}/);
  assert.match(prs, /\.github\/scripts\/hold-reviewed-pr\.sh "\$BRANCH" "\$\{packages\[@\]\}"/);
  assert.match(prs, /id: pr\n +if: \$\{\{ steps\.apply\.outcome == 'success' && steps\.should_push\.outputs\.push == 'true' && steps\.hold\.outcome != 'failure' \}\}/);
  assert.doesNotMatch(prs, /^ +(contents|pull-requests|actions): write$/m);
});

// The shell a workflow step runs, read from the YAML, so a test runs the
// exact block the runner would.
function runBlock(file, step) {
  const text = readFileSync(join(__dirname, '../.github/workflows', file), 'utf8');
  const lines = text.split('\n');
  const at = lines.findIndex(line => line.trim() === `- name: ${step}`);
  assert.ok(at >= 0, step);
  const run = lines.findIndex((line, i) => i > at && /^\s+run: \|$/.test(line));
  const indent = lines[run].search(/\S/) + 2;
  const body = [];
  for (const line of lines.slice(run + 1)) {
    if (line.trim() && line.search(/\S/) < indent) break;
    body.push(line.slice(indent));
  }
  return body.join('\n');
}

// A fake gh for the merge App's steps: each PR's auto-merge state in a JSON
// file, every call logged, gh pr merge arming the PR unless it is listed as
// failing, and gh pr view failing for the PRs listed.
function armFixture(prs, { failMerge = [], failView = [], failDisable = [], failMergeTransition = {} } = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'arm-'));
  const bin = join(dir, 'bin');
  mkdirSync(bin);
  const state = join(dir, 'prs.json');
  writeFileSync(state, JSON.stringify(prs));
  writeFileSync(join(bin, 'gh'), `#!/usr/bin/env node
const fs = require('fs');
const { execFileSync } = require('node:child_process');
fs.appendFileSync(${JSON.stringify(join(dir, 'calls'))}, process.argv.slice(2).join(' ') + '\\n');
const prs = JSON.parse(fs.readFileSync(${JSON.stringify(state)}, 'utf8'));
const args = process.argv.slice(2);
const n = args.find(a => /^[1-9][0-9]{0,9}$/.test(a));
if (args[0] === 'pr' && args[1] === 'view') {
  if (${JSON.stringify(failView)}.includes(n) || prs[n]?.failView) process.exit(1);
  const pr = prs[n];
  const fields = args[args.indexOf('--json') + 1].split(',');
  const jq = args[args.indexOf('--jq') + 1];
  const all = {
    state: pr.state || 'OPEN',
    isDraft: Boolean(pr.isDraft),
    baseRefName: pr.base || 'master',
    headRefOid: pr.head || '',
    autoMergeRequest: pr.armed ? {} : null,
  };
  const picked = Object.fromEntries(fields.map(k => [k, all[k]]));
  process.stdout.write(execFileSync('jq', ['-r', jq], { input: JSON.stringify(picked), encoding: 'utf8' }));
} else if (args[0] === 'pr' && args[1] === 'merge') {
  if (args.includes('--disable-auto')) {
    if (${JSON.stringify(failDisable)}.includes(n)) process.exit(1);
    prs[n].armed = false;
  } else if (Object.prototype.hasOwnProperty.call(${JSON.stringify(failMergeTransition)}, n)) {
    const { exit = 1, ...patch } = ${JSON.stringify(failMergeTransition)}[n];
    Object.assign(prs[n], patch);
    fs.writeFileSync(${JSON.stringify(state)}, JSON.stringify(prs));
    process.exit(exit);
  } else if (${JSON.stringify(failMerge)}.includes(n)) process.exit(1);
  else prs[n].armed = true;
  fs.writeFileSync(${JSON.stringify(state)}, JSON.stringify(prs));
}
`, { mode: 0o755 });
  const plan = entries => writeFileSync(join(dir, 'arm-plan.json'), JSON.stringify(entries));
  const run = (script, env = {}) => spawnSync('bash', ['-eo', 'pipefail', '-c', script], {
    encoding: 'utf8',
    env: { ...process.env, PATH: `${bin}:${process.env.PATH}`, RUNNER_TEMP: dir, GITHUB_REPOSITORY: 'omacom/omarchy-pkgs', ...env },
  });
  const calls = () => { try { return readFileSync(join(dir, 'calls'), 'utf8').trim().split('\n'); } catch { return []; } };
  const outcomes = () => JSON.parse(readFileSync(join(dir, 'armed/armed.outcomes'), 'utf8'));
  return { plan, run, calls, outcomes, cleanup: () => rmSync(dir, { recursive: true, force: true }) };
}

const sha = c => c.repeat(40);
const enable = (branch, number, head, method = 'merge') => ({ branch, number, action: 'enable', head_sha: sha(head), base: 'master', method });

test('the arm job arms what the plan judged, at the judged head, and reports the rest', () => {
  const f = armFixture({ 101: { head: sha('a') }, 102: { armed: true, head: sha('b') }, 103: {}, 104: {},
    105: { head: sha('e') }, 106: { head: sha('f'), base: 'rc' }, 107: { head: sha('9'), isDraft: true },
    108: { head: sha('8'), state: 'MERGED' } });
  try {
    f.plan([
      enable('auto/sync-upstream-a', '101', 'a'),
      enable('auto/sync-upstream-b', '102', 'b'),
      enable('auto/sync-upstream-e', '105', '5'), // pushed since it was judged
      enable('auto/sync-upstream-f', '106', 'f'), // retargeted since
      enable('auto/sync-upstream-g', '107', '9'), // drafted since
      enable('auto/sync-upstream-h', '108', '8'), // merged since: the update landed
      { branch: 'auto/sync-upstream-c', number: '103', outcome: 'refused', reason: 'PR is a draft' },
      { branch: 'auto/sync-upstream-d', number: '104', outcome: 'success', reason: 'already merged' },
    ]);
    const result = f.run(runBlock('package-prs.yml', 'Arm auto-merge on each PR'), { REPORT: 'true' });
    assert.equal(result.status, 0, result.stdout + result.stderr);
    const merges = f.calls().filter(call => call.startsWith('pr merge'));
    assert.deepEqual(merges, [`pr merge --auto --merge --match-head-commit ${sha('a')} 101 -R omacom/omarchy-pkgs`]);
    const outcomes = f.outcomes();
    for (const branch of ['e', 'f', 'g']) {
      assert.equal(outcomes[`auto/sync-upstream-${branch}`].outcome, 'failure', branch);
      assert.match(outcomes[`auto/sync-upstream-${branch}`].reason, /^moved since it was judged: /, branch);
      delete outcomes[`auto/sync-upstream-${branch}`];
    }
    assert.deepEqual(outcomes['auto/sync-upstream-h'], { number: '108', outcome: 'success', reason: 'merged' });
    delete outcomes['auto/sync-upstream-h'];
    assert.deepEqual(outcomes, {
      'auto/sync-upstream-a': { number: '101', outcome: 'success', reason: '' },
      'auto/sync-upstream-b': { number: '102', outcome: 'success', reason: '' },
      'auto/sync-upstream-c': { number: '103', outcome: 'refused', reason: 'PR is a draft' },
      'auto/sync-upstream-d': { number: '104', outcome: 'success', reason: 'already merged' },
    });
    assert.match(result.stdout, /::warning::Could not enable auto-merge on #103 \(auto\/sync-upstream-c\): refused, PR is a draft/);
  } finally { f.cleanup(); }
});

test('one PR that cannot be armed does not stop the others, and fails the job without a report', () => {
  for (const report of ['true', 'false']) {
    const f = armFixture({ 101: { head: sha('a') }, 102: {}, 103: { head: sha('c') }, 104: {} }, { failMerge: ['101'], failView: ['102'] });
    try {
      f.plan([
        enable('auto/sync-upstream-a', '101', 'a'),
        enable('auto/sync-upstream-b', '102', 'b'),
        enable('auto/sync-upstream-e', '104', 'g'), // not a SHA
        enable('auto/sync-upstream-c', '103', 'c'),
      ]);
      const result = f.run(runBlock('package-prs.yml', 'Arm auto-merge on each PR'), { REPORT: report });
      assert.equal(result.status, report === 'true' ? 0 : 1, report + result.stdout + result.stderr);
      const outcomes = f.outcomes();
      assert.deepEqual(Object.fromEntries(Object.entries(outcomes).map(([b, o]) => [b, o.outcome])), {
        'auto/sync-upstream-a': 'failure', 'auto/sync-upstream-b': 'failure',
        'auto/sync-upstream-e': 'failure', 'auto/sync-upstream-c': 'success',
      });
      assert.equal(outcomes['auto/sync-upstream-b'].reason, 'could not read the PR');
      assert.equal(outcomes['auto/sync-upstream-e'].reason, 'bad plan entry');
      assert.ok(!f.calls().some(call => call.includes(' 104 ')), 'a bad entry calls nothing');
    } finally { f.cleanup(); }
  }
});

test('an empty plan arms nothing and passes', () => {
  const f = armFixture({});
  try {
    f.plan([]);
    const result = f.run(runBlock('package-prs.yml', 'Arm auto-merge on each PR'), { REPORT: 'false' });
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.deepEqual(f.outcomes(), {});
    assert.deepEqual(f.calls(), []);
  } finally { f.cleanup(); }
});

test('the arm job accepts a peer merge or arm at the judged head/base and fails closed otherwise', () => {
  const cases = [
    ['101', 'a', { head: sha('a') }, { state: 'MERGED', armed: false }, 'success', ''],
    ['102', 'b', { head: sha('b') }, { state: 'OPEN', armed: true }, 'success', ''],
    ['103', 'c', { head: sha('c') }, { state: 'CLOSED', armed: false }, 'failure', 'gh pr merge failed'],
    ['104', 'd', { head: sha('d') }, null, 'failure', 'gh pr merge failed'],
    ['105', 'e', { head: sha('e') }, { failView: true }, 'failure', 'gh pr merge failed'],
    ['106', 'f', { head: sha('f') }, { state: 'MERGED', head: sha('9'), armed: false }, 'failure', 'gh pr merge failed'],
    ['107', '1', { head: sha('1') }, { state: 'OPEN', base: 'rc', armed: true }, 'failure', 'gh pr merge failed'],
    ['108', '2', { head: sha('2') }, { exit: 0, state: 'MERGED', base: 'rc', armed: false }, 'failure', 'gh pr merge failed'],
    ['109', '3', { head: sha('9'), state: 'MERGED' }, undefined, 'failure', `moved since it was judged: MERGED false master ${sha('9')}`],
    ['110', '4', { head: sha('4') }, { exit: 0, state: 'MERGED', armed: false }, 'success', ''],
  ];
  const prs = Object.fromEntries(cases.map(([n, , pr]) => [n, pr]));
  const failMergeTransition = Object.fromEntries(cases.filter(([, , , t]) => t).map(([n, , , t]) => [n, t]));
  const f = armFixture(prs, { failMerge: ['104'], failMergeTransition });
  try {
    f.plan(cases.map(([n, c]) => enable(`auto/sync-upstream-${c}`, n, c)));
    const result = f.run(runBlock('package-prs.yml', 'Arm auto-merge on each PR'), { REPORT: 'false' });
    assert.equal(result.status, 1, result.stdout + result.stderr);
    const expected = Object.fromEntries(cases.map(([n, c, , , outcome, reason]) =>
      [`auto/sync-upstream-${c}`, { number: n, outcome, reason }]));
    assert.deepEqual(f.outcomes(), expected);
  } finally { f.cleanup(); }
});

test('auto-merge acts only when the live state needs it, and a failed lookup is never "not armed"', () => {
  const choose = join(__dirname, '../.github/scripts/auto-merge-action.sh');
  const cases = [[true, 'true', 'false', 'none'], [false, 'true', 'false', 'enable'],
    [true, 'false', 'true', 'withdraw'], [false, 'false', 'true', 'none'], [false, 'false', 'false', 'none']];
  for (const [armed, on, off, action] of cases) {
    const f = armFixture({ 7: { armed } });
    try {
      const result = f.run(`${choose} 7 ${on} ${off}`);
      assert.equal(result.status, 0, result.stderr);
      assert.equal(result.stdout.trim().split('\n').at(-1), `action=${action}`, JSON.stringify([armed, on, off]));
    } finally { f.cleanup(); }
  }
  const apply = runBlock('auto-merge-pr.yml', 'Arm or withdraw auto-merge');
  const env = { PR: '7', HEAD_SHA: sha('a'), BASE: 'master', METHOD: 'squash' };
  const scenarios = [
    // [state, options, action, exit status, what gh pr merge was asked]
    [false, {}, 'withdraw', 0, []], // already gone: done
    [true, {}, 'withdraw', 0, ['pr merge --disable-auto 7 -R omacom/omarchy-pkgs']],
    [true, { failDisable: ['7'] }, 'withdraw', 1, ['pr merge --disable-auto 7 -R omacom/omarchy-pkgs']],
    [true, { failView: ['7'] }, 'withdraw', 1, []],
    [false, { failView: ['7'] }, 'enable', 1, []],
    [false, {}, 'enable', 0, [`pr merge --auto --squash --match-head-commit ${sha('a')} 7 -R omacom/omarchy-pkgs`]],
    [false, { failMerge: ['7'] }, 'enable', 1, [`pr merge --auto --squash --match-head-commit ${sha('a')} 7 -R omacom/omarchy-pkgs`]],
    // Moved between the decision and the write: nothing is armed.
    [false, { pr: { base: 'rc' } }, 'enable', 0, []],
    [false, { pr: { head: sha('b') } }, 'enable', 0, []],
    [false, { pr: { isDraft: true } }, 'enable', 0, []],
  ];
  for (const [armed, { pr = {}, ...options }, action, status, merges] of scenarios) {
    const f = armFixture({ 7: { armed, head: sha('a'), ...pr } }, options);
    try {
      const result = f.run(apply, { ...env, ACTION: action });
      const label = JSON.stringify([armed, options, action]);
      assert.equal(result.status, status, label + result.stdout + result.stderr);
      assert.deepEqual(f.calls().filter(call => call.startsWith('pr merge')), merges, label);
    } finally { f.cleanup(); }
  }
  for (const bad of ['1e2', '0x10', '07', 'auto/sync-upstream-a', '']) {
    const f = armFixture({});
    try {
      assert.notEqual(f.run(`${choose} '${bad}' true false`).status, 0, bad);
      assert.notEqual(f.run(apply, { ...env, PR: bad, ACTION: 'enable' }).status, 0, bad);
      assert.deepEqual(f.calls(), [], bad);
    } finally { f.cleanup(); }
  }
});

// One PR per package, except packages pinned from the same upstream branch,
// which move in lockstep and so share one.
const groupsScript = join(__dirname, '../.github/scripts/package-pr-groups.sh');
test('package PRs split per package and keep branch siblings and lockstep groups together', () => {
  const dir = mkdtempSync(join(tmpdir(), 'package-pr-groups-'));
  try {
    const git = (...args) => execFileSync('git', ['-C', dir, '-c', 'user.name=T', '-c', 'user.email=t@t', ...args]);
    git('init', '-q');
    const write = (name, watch, extra = {}) => {
      const pkg = join(dir, 'pkgbuilds', name);
      mkdirSync(join(pkg, '.omarchy'), { recursive: true });
      writeFileSync(join(pkg, 'PKGBUILD'), `pkgname=${name}\npkgver=1\npkgrel=1\n`);
      writeFileSync(join(pkg, '.omarchy/package.json'), JSON.stringify({ ...extra, upstream: { watch } }));
    };
    const branch = { git_branch: 'https://github.com/omacom/omarchy.git', branch: 'quattro' };
    write('omarchy-dev', branch);
    write('omarchy-settings-dev', branch);
    write('omasnap-git', { git_branch: 'https://github.com/omacom/omasnap.git', branch: 'main' });
    write('zed', { github: 'zed-industries/zed' });
    write('speakersafetyd', { git_tags: 'https://github.com/AsahiLinux/speakersafetyd.git' }, { review: true });
    write('untouched', { github: 'x/y' });
    write('nvidia-utils', undefined, { lockstep: 'nvidia' });
    write('linux-omarchy', undefined, { lockstep: 'nvidia' });
    write('linux-omarchy-dtbs', undefined, { rebuild_on: ['linux-omarchy'], rebuild_in_pr: true });
    write('linux-omarchy-efi-signed', undefined, { rebuild_on: ['linux-omarchy', 'linux-omarchy-dtbs'], rebuild_in_pr: true });
    git('add', '.');
    git('commit', '-qm', 'base');
    for (const name of ['omarchy-dev', 'omarchy-settings-dev', 'omasnap-git', 'zed', 'speakersafetyd', 'nvidia-utils', 'linux-omarchy', 'linux-omarchy-dtbs', 'linux-omarchy-efi-signed']) {
      writeFileSync(join(dir, 'pkgbuilds', name, 'PKGBUILD'), `pkgname=${name}\npkgver=2\npkgrel=1\n`);
    }
    const patch = join(dir, 'pins.patch');
    const groups = JSON.parse(execFileSync(groupsScript, ['auto/track-branches', patch], { cwd: dir, encoding: 'utf8' }));
    assert.deepEqual(groups, [
      { branch: 'auto/track-branches-linux-omarchy-linux-omarchy-dtbs-linux-omarchy-e-a2da5f5d9a', packages: 'linux-omarchy linux-omarchy-dtbs linux-omarchy-efi-signed nvidia-utils', review: true },
      { branch: 'auto/track-branches-omarchy-dev-omarchy-settings-dev', packages: 'omarchy-dev omarchy-settings-dev' },
      { branch: 'auto/track-branches-omasnap-git', packages: 'omasnap-git' },
      { branch: 'auto/track-branches-speakersafetyd', packages: 'speakersafetyd', review: true },
      { branch: 'auto/track-branches-zed', packages: 'zed' },
    ]);

    // Multi-trigger rebuild_in_pr package must unify distinct changed triggers into one PR.
    const dir2 = mkdtempSync(join(tmpdir(), 'pr-groups-multi-'));
    try {
      const git2 = (...args) => execFileSync('git', args, { cwd: dir2, encoding: 'utf8', env: { ...process.env, GIT_AUTHOR_NAME: 't', GIT_AUTHOR_EMAIL: 't@t', GIT_COMMITTER_NAME: 't', GIT_COMMITTER_EMAIL: 't@t' } });
      git2('init', '-q');
      for (const [pkg, meta] of [
        ['linux-omarchy-dtbs', { source: 'local' }],
        ['systemd-stub-omarchy', { source: 'local' }],
        ['linux-omarchy-efi-signed', { source: 'local', rebuild_on: ['linux-omarchy-dtbs', 'systemd-stub-omarchy'], rebuild_in_pr: true }],
      ]) {
        mkdirSync(join(dir2, 'pkgbuilds', pkg, '.omarchy'), { recursive: true });
        writeFileSync(join(dir2, 'pkgbuilds', pkg, 'PKGBUILD'), `pkgname=${pkg}\npkgver=1\npkgrel=1\n`);
        writeFileSync(join(dir2, 'pkgbuilds', pkg, '.omarchy', 'package.json'), JSON.stringify(meta));
      }
      git2('add', '.');
      git2('commit', '-qm', 'base');
      for (const pkg of ['linux-omarchy-dtbs', 'systemd-stub-omarchy', 'linux-omarchy-efi-signed']) {
        writeFileSync(join(dir2, 'pkgbuilds', pkg, 'PKGBUILD'), `pkgname=${pkg}\npkgver=1\npkgrel=2\n`);
      }
      const g2 = JSON.parse(execFileSync(groupsScript, ['auto/track-branches', join(dir2, 'p2.patch')], { cwd: dir2, encoding: 'utf8' }));
      assert.equal(g2.length, 1);
      assert.equal(g2[0].packages, 'linux-omarchy-dtbs linux-omarchy-efi-signed systemd-stub-omarchy');
      assert.equal(g2[0].review, true);
    } finally {
      rmSync(dir2, { recursive: true, force: true });
    }
    assert.match(readFileSync(patch, 'utf8'), /pkgbuilds\/zed\/PKGBUILD/);
    git('checkout', '-q', '--', 'pkgbuilds');
    assert.deepEqual(JSON.parse(execFileSync(groupsScript, ['auto/sync-upstream', patch], { cwd: dir, encoding: 'utf8' })), []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('every EFI_PACKAGES recipe is grouped with review: true so planArms skips it', async () => {
  const { EFI_PACKAGES } = require('../.github/scripts/auto-merge-pr.cjs');
  assert.ok(EFI_PACKAGES instanceof Set && EFI_PACKAGES.size > 0);
  const dir = mkdtempSync(join(tmpdir(), 'package-pr-groups-efi-'));
  try {
    const git = (...args) => execFileSync('git', ['-C', dir, '-c', 'user.name=T', '-c', 'user.email=t@t', ...args]);
    git('init', '-q');
    for (const name of EFI_PACKAGES) {
      const pkg = join(dir, 'pkgbuilds', name);
      mkdirSync(join(pkg, '.omarchy'), { recursive: true });
      writeFileSync(join(pkg, 'PKGBUILD'), `pkgname=${name}\npkgver=1\npkgrel=1\n`);
      writeFileSync(join(pkg, '.omarchy/package.json'), JSON.stringify({ source: 'local' }));
    }
    git('add', '.');
    git('commit', '-qm', 'base');
    for (const name of EFI_PACKAGES) {
      writeFileSync(join(dir, 'pkgbuilds', name, 'PKGBUILD'), `pkgname=${name}\npkgver=1\npkgrel=2\n`);
    }
    // Invoke via bare relative path (.github/scripts/package-pr-groups.sh),
    // matching sync-upstream.yml and sync-rebuilds.yml.
    mkdirSync(join(dir, '.github'), { recursive: true });
    symlinkSync(join(__dirname, '../.github/scripts'), join(dir, '.github/scripts'));
    const groups = JSON.parse(execFileSync('.github/scripts/package-pr-groups.sh', ['auto/sync-rebuilds', join(dir, 'pins.patch')], { cwd: dir, encoding: 'utf8' }));
    assert.equal(groups.length, EFI_PACKAGES.size);
    for (const group of groups) {
      assert.equal(group.review, true, `${group.packages} must carry review: true`);
    }
    const github = { rest: { repos: { get: async () => ({ data: { default_branch: 'master' } }) } } };
    const plan = await planArms({ github, context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' } }, core: { info() {} }, groups });
    assert.deepEqual(plan, []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('sync-rebuilds auto-merges reviewed upstream-tracked non-EFI packages while still holding upstream syncs, rebuild-only reviewed packages, and EFI recipes', () => {
  const dir = mkdtempSync(join(tmpdir(), 'package-pr-groups-rebuilds-review-'));
  try {
    const git = (...args) => execFileSync('git', ['-C', dir, '-c', 'user.name=T', '-c', 'user.email=t@t', ...args]);
    git('init', '-q');
    const write = (name, meta, hook = false) => {
      const pkg = join(dir, 'pkgbuilds', name);
      mkdirSync(join(pkg, '.omarchy'), { recursive: true });
      writeFileSync(join(pkg, 'PKGBUILD'), `pkgname=${name}\npkgver=1\npkgrel=1\n`);
      writeFileSync(join(pkg, '.omarchy/package.json'), JSON.stringify(meta));
      if (hook) writeFileSync(join(pkg, '.omarchy/upstream.sh'), '#!/bin/sh\necho "{}"\n');
    };
    write('mesa', {
      source: 'local',
      review: true,
      upstream: { watch: { git_tags: 'https://gitlab.freedesktop.org/mesa/mesa.git', pattern: 'mesa-(?P<version>[0-9.]+)$' } },
      rebuild_on: ['libdisplay-info'],
    });
    write('hooked-reviewed', {
      source: 'local',
      review: true,
      rebuild_on: ['libdisplay-info'],
    }, true);
    write('rebuild-only-reviewed', {
      source: 'local',
      review: true,
      rebuild_on: ['libdisplay-info'],
    });
    write('fwupd-efi-omarchy-signed', {
      source: 'local',
      review: true,
      upstream: { watch: { github: 'fwupd/fwupd-efi', pattern: '(?P<version>[0-9.]+)' } },
      rebuild_on: ['sbsigntools'],
    });
    git('add', '.');
    git('commit', '-qm', 'base');
    for (const name of ['mesa', 'hooked-reviewed', 'rebuild-only-reviewed', 'fwupd-efi-omarchy-signed']) {
      writeFileSync(join(dir, 'pkgbuilds', name, 'PKGBUILD'), `pkgname=${name}\npkgver=1\npkgrel=2\n`);
    }

    const rebuildGroups = JSON.parse(execFileSync(groupsScript, ['auto/sync-rebuilds', join(dir, 'rebuilds.patch')], { cwd: dir, encoding: 'utf8' }));
    assert.deepEqual(rebuildGroups, [
      { branch: 'auto/sync-rebuilds-fwupd-efi-omarchy-signed', packages: 'fwupd-efi-omarchy-signed', review: true },
      { branch: 'auto/sync-rebuilds-hooked-reviewed', packages: 'hooked-reviewed' },
      { branch: 'auto/sync-rebuilds-mesa', packages: 'mesa' },
      { branch: 'auto/sync-rebuilds-rebuild-only-reviewed', packages: 'rebuild-only-reviewed', review: true },
    ]);

    const upstreamGroups = JSON.parse(execFileSync(groupsScript, ['auto/sync-upstream', join(dir, 'upstream.patch')], { cwd: dir, encoding: 'utf8' }));
    assert.deepEqual(upstreamGroups, [
      { branch: 'auto/sync-upstream-fwupd-efi-omarchy-signed', packages: 'fwupd-efi-omarchy-signed', review: true },
      { branch: 'auto/sync-upstream-hooked-reviewed', packages: 'hooked-reviewed', review: true },
      { branch: 'auto/sync-upstream-mesa', packages: 'mesa', review: true },
      { branch: 'auto/sync-upstream-rebuild-only-reviewed', packages: 'rebuild-only-reviewed', review: true },
    ]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

// hold-reviewed-pr.sh against a fake gh: a recorded log of calls, and a PR
// state file the fake's mutations change unless `stuck` pins it.
const holdScript = join(__dirname, '../.github/scripts/hold-reviewed-pr.sh');
function holdFixture({ pr = '41', draft = false, armed = true, stuck = false, sameContent = false } = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'hold-reviewed-pr-'));
  const git = (cwd, ...args) => execFileSync('git', ['-C', cwd, '-c', 'user.name=T', '-c', 'user.email=t@t', ...args]);
  const origin = join(dir, 'origin.git');
  const work = join(dir, 'work');
  execFileSync('git', ['init', '-q', '--bare', origin]);
  mkdirSync(join(work, 'pkgbuilds/speakersafetyd'), { recursive: true });
  git(work, 'init', '-q');
  git(work, 'remote', 'add', 'origin', origin);
  writeFileSync(join(work, 'pkgbuilds/speakersafetyd/PKGBUILD'), 'pkgver=3.0.0\n');
  git(work, 'add', '.');
  git(work, 'commit', '-qm', 'reviewed update');
  git(work, 'push', '-q', 'origin', 'HEAD:refs/heads/auto/sync-upstream-speakersafetyd');
  if (!sameContent) writeFileSync(join(work, 'pkgbuilds/speakersafetyd/PKGBUILD'), 'pkgver=3.0.1\n');
  const bin = join(dir, 'bin');
  mkdirSync(bin);
  const stateFile = join(dir, 'state');
  writeFileSync(stateFile, `${draft} ${armed}\n`);
  writeFileSync(join(bin, 'gh'), `#!/bin/bash
echo "$*" >> "${join(dir, 'calls')}"
read -r draft armed < "${stateFile}"
case "$1 $2" in
  "api -X") echo "${pr}" ;;
  "pr view") echo "$draft $armed" ;;
  "pr merge") ${stuck ? 'true' : `echo "$draft false" > "${stateFile}"`} ;;
  "pr ready") ${stuck ? 'true' : `echo "true $armed" > "${stateFile}"`} ;;
esac
`, { mode: 0o755 });
  const run = () => spawnSync(holdScript, ['auto/sync-upstream-speakersafetyd', 'speakersafetyd'], {
    cwd: work, encoding: 'utf8',
    env: { ...process.env, PATH: `${bin}:${process.env.PATH}`, GITHUB_REPOSITORY: 'omacom/omarchy-pkgs' },
  });
  const calls = () => { try { return readFileSync(join(dir, 'calls'), 'utf8').trim().split('\n'); } catch { return []; } };
  return { run, calls, cleanup: () => rmSync(dir, { recursive: true, force: true }) };
}
const mutations = calls => calls.filter(call => /^pr (merge|ready)/.test(call));

test('a newer update re-drafts a ready, armed reviewed PR and checks both before the push', () => {
  const f = holdFixture();
  try {
    const result = f.run();
    assert.equal(result.status, 0, result.stdout + result.stderr);
    // Only this repository's PR into master: a fork may use the same branch name.
    assert.match(f.calls()[0], /^api -X GET repos\/omacom\/omarchy-pkgs\/pulls -f head=omacom:auto\/sync-upstream-speakersafetyd -f base=master -f state=open --jq /);
    assert.deepEqual(mutations(f.calls()), ['pr merge --disable-auto 41 -R omacom/omarchy-pkgs', 'pr ready --undo 41 -R omacom/omarchy-pkgs']);
    assert.match(f.calls().at(-1), /^pr view 41 /, 'the state is read back after the change');
    assert.match(result.stdout, /#41 is back to a draft with auto-merge off/);
  } finally { f.cleanup(); }
});

test('a reviewed PR that stays ready or armed stops the push', () => {
  const f = holdFixture({ stuck: true });
  try {
    const result = f.run();
    assert.equal(result.status, 1);
    assert.match(result.stdout, /#41 is still draft=false auto-merge=true: not pushing/);
  } finally { f.cleanup(); }
});

test('a reviewed PR already carrying the same update, or no PR at all, is left alone', () => {
  for (const options of [{ sameContent: true }, { pr: '' }]) {
    const f = holdFixture(options);
    try {
      const result = f.run();
      assert.equal(result.status, 0, result.stdout + result.stderr);
      assert.deepEqual(mutations(f.calls()), [], JSON.stringify(options));
    } finally { f.cleanup(); }
  }
});

test('a draft without auto-merge needs no change but is still checked', () => {
  const f = holdFixture({ draft: true, armed: false });
  try {
    const result = f.run();
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.deepEqual(mutations(f.calls()), []);
    assert.equal(f.calls().filter(call => call.startsWith('pr view')).length, 2);
  } finally { f.cleanup(); }
});

const { decide } = require('../.github/scripts/auto-merge-pr.cjs');
const repository = 'omacom/omarchy-pkgs';
const mergeable = (overrides = {}) => ({
  state: 'open', draft: false, labels: [], changed_files: 2,
  base: { ref: 'master', repo: { full_name: repository, default_branch: 'master' } },
  head: { ref: 'superwhisper-bin', repo: { full_name: repository } }, ...overrides,
});
const packageFiles = [{ filename: 'pkgbuilds/superwhisper-bin/PKGBUILD' },
  { filename: 'pkgbuilds/superwhisper-bin/.omarchy/package.json' }];

test('auto-merge requires bot status and rejects human, collaborator, vouched, and build-approved PRs', () => {
  assert.equal(decide({ pr: mergeable(), files: packageFiles, vouchStatus: 'bot', repository }).enable, true);
  const labelled = mergeable({ labels: [{ name: 'build-approved' }] });
  for (const vouchStatus of ['collaborator', 'vouched', 'unknown', 'non-bot', 'denounced', '', undefined, 'error']) {
    assert.equal(decide({ pr: mergeable(), files: packageFiles, vouchStatus, repository }).enable, false, String(vouchStatus));
    assert.equal(decide({ pr: labelled, files: packageFiles, vouchStatus, repository }).enable, false, `${vouchStatus} labelled`);
  }
});

test('auto-merge leaves EFI-signed kernel and bootloader recipes for manual review', () => {
  const { EFI_PACKAGES } = require('../.github/scripts/auto-merge-pr.cjs');
  const rawTargets = JSON.parse(readFileSync(join(__dirname, '../helpers/signing-targets.json'), 'utf8'));
  const expected = new Set([
    ...rawTargets.efi.map(e => e.package),
    ...rawTargets.aarch64_efi_chain,
    ...rawTargets.modules.map(m => m.package),
  ]);
  assert.deepEqual([...EFI_PACKAGES].sort(), [...expected].sort());
  for (const dir of ['linux-omarchy', 'linux-omarchy-eevdf', 'linux-omarchy-aarch64', 'linux-omarchy-dtbs', 'systemd-stub-omarchy', 'linux-omarchy-efi-signed', 'systemd-boot-omarchy-signed', 'fwupd-efi-omarchy-signed', 'linux-omarchy-modules', 'linux-omarchy-aarch64-modules', 'linux-omarchy-eevdf-modules']) {
    assert.ok(EFI_PACKAGES.has(dir), dir);
    const files = [{ filename: `pkgbuilds/${dir}/PKGBUILD` }];
    const decision = decide({ pr: mergeable({ changed_files: 1 }), files, vouchStatus: 'bot', repository });
    assert.equal(decision.enable, false, dir);
    assert.match(decision.reason, /EFI/);
  }
});

test('auto-merge-pr.cjs loads signing-targets.json independent of cwd and lazily for sparse gate checkout', () => {
  const scriptPath = join(__dirname, '../.github/scripts/auto-merge-pr.cjs');
  const fromTmp = execFileSync(process.execPath, [
    '-e',
    'const { EFI_PACKAGES } = require(process.argv[1]); console.log(JSON.stringify([...EFI_PACKAGES].sort()));',
    scriptPath,
  ], { cwd: '/tmp', encoding: 'utf8' });
  const { EFI_PACKAGES } = require('../.github/scripts/auto-merge-pr.cjs');
  assert.deepEqual(JSON.parse(fromTmp), [...EFI_PACKAGES].sort());

  // Sparse checkout (.github only, no helpers/signing-targets.json): authorStatus/vouchedStatus
  // work without helpers/, while EFI_PACKAGES and decide() fail closed.
  const sparse = mkdtempSync(join(tmpdir(), 'auto-merge-sparse-'));
  try {
    const scriptsDir = join(sparse, '.github/scripts');
    mkdirSync(scriptsDir, { recursive: true });
    const sparseCopy = join(scriptsDir, 'auto-merge-pr.cjs');
    writeFileSync(sparseCopy, readFileSync(scriptPath, 'utf8'));
    const checkSparse = execFileSync(process.execPath, [
      '-e',
      `const mod = require(process.argv[1]);
       const pr = JSON.parse(process.argv[2]);
       const repository = JSON.parse(process.argv[3]);
       if (mod.vouchedStatus('github:alice', 'alice') !== 'vouched') process.exit(2);
       for (const [code, fn] of [
         [3, () => void mod.EFI_PACKAGES],
         [4, () => mod.decide({ pr, files: [{ filename: 'pkgbuilds/zed/PKGBUILD' }], vouchStatus: 'bot', repository })],
       ]) {
         let matched = false;
         try { fn(); } catch (err) {
           matched = err && err.code === 'ENOENT' && /signing-targets\.json/.test(err.message);
         }
         if (!matched) process.exit(code);
       }
       console.log('ok');`,
      sparseCopy,
      JSON.stringify(mergeable({ changed_files: 1 })),
      JSON.stringify(repository),
    ], { cwd: sparse, encoding: 'utf8' });
    assert.equal(checkSparse.trim(), 'ok');
  } finally {
    rmSync(sparse, { recursive: true, force: true });
  }
});

test('auto-merge only lands PRs that change nothing outside pkgbuilds/', () => {
  const check = files => decide({ pr: mergeable(), files, vouchStatus: 'bot', repository }).enable;
  assert.equal(check(packageFiles), true);
  assert.equal(check([...packageFiles, { filename: '.github/workflows/publish.yml' }]), false);
  assert.equal(check([{ filename: 'bin/build' }]), false);
  assert.equal(check([{ filename: 'pkgbuilds/x/PKGBUILD', previous_filename: 'helpers/x.sh' }]), false);
  assert.equal(check([]), false);
});

test('auto-merge accepts a new test file, never a change to test.yml or an existing test', () => {
  const check = files => decide({ pr: mergeable({ changed_files: files.length }), files, vouchStatus: 'bot', repository }).enable;
  const wiring = patch => ({ filename: '.github/workflows/test.yml', status: 'modified', patch });
  const newTest = { filename: 'tests/superwhisper-bin-install.sh', status: 'added' };
  assert.equal(check([...packageFiles, newTest]), true);
  // The merge App has no Workflows permission, and a workflow change needs a
  // maintainer anyway, however small.
  const adds = '@@ -67,6 +67,7 @@ jobs:\n               ./tests/voxtype-bin-install.sh\n+              ./tests/superwhisper-bin-install.sh';
  assert.equal(check([...packageFiles, newTest, wiring(adds)]), false);
  // An existing test can run on master with write access; editing it is not a package change.
  assert.equal(check([...packageFiles, { filename: 'tests/build-isolation.sh', status: 'modified' }]), false);
});

test('auto-merge only lands PRs into the default branch', () => {
  const check = base => decide({ pr: mergeable({ base }), files: packageFiles, vouchStatus: 'bot', repository });
  assert.equal(check({ ref: 'master', repo: { full_name: repository, default_branch: 'master' } }).enable, true);
  // rc has no required checks: an armed PR into it would merge at once, unbuilt.
  const rc = check({ ref: 'rc', repo: { full_name: repository, default_branch: 'master' } });
  assert.equal(rc.enable, false);
  assert.match(rc.reason, /targets rc/);
  assert.equal(check(undefined).enable, false);
  const text = readFileSync(join(__dirname, '../.github/workflows/auto-merge-pr.yml'), 'utf8');
  // Every base triggers the workflow, so a PR moved off master (edited)
  // loses auto-merge instead of keeping it unseen.
  assert.match(text, /pull_request_target:\n    types: \[[^\]]*\bedited\b[^\]]*\]\n/);
  assert.doesNotMatch(text, /pull_request_target:\n    branches:/);
});

test('auto-merge refuses a PR whose file list the API cut short', () => {
  const check = changed_files => decide({ pr: mergeable({ changed_files }), files: packageFiles, vouchStatus: 'bot', repository });
  assert.equal(check(2).enable, true);
  const cut = check(3001);
  assert.equal(cut.enable, false);
  assert.match(cut.reason, /3001 files/);
});

test('sync PRs land as merge commits and other PRs squash', () => {
  const method = pr => decide({ pr, files: packageFiles, vouchStatus: 'bot', repository }).method;
  assert.equal(method(mergeable({ head: { ref: 'auto/sync-upstream-zed', repo: { full_name: repository } } })), 'merge');
  assert.equal(method(mergeable()), 'squash');
  // A fork's auto/ branch is not a sync lane.
  assert.equal(method(mergeable({ head: { ref: 'auto/sync-upstream-zed', repo: { full_name: 'someone/omarchy-pkgs' } } })), 'squash');
});

test('auto-merge accepts regenerated owners.json directories, never a change to an approval', () => {
  const file = { filename: 'release/owners.json', status: 'modified' };
  const owners = (approved, dirs) => JSON.stringify({ version: 2, approved, dirs });
  const dir = (name, names) => ({ dir: name, pkgbase: name, arches: ['x86_64'], names, provides: [], replaces: [] });
  const sudo = { dir: 'weather', kind: 'replaces', name: 'sudo', arches: ['x86_64'] };
  const base = owners([], [dir('walker', ['walker'])]);
  const check = (head, files = [...packageFiles, file]) =>
    decide({ pr: mergeable(), files, vouchStatus: 'bot', repository, owners: { base, head } }).enable;
  // A new package, and a renamed one: only directories change.
  assert.equal(check(owners([], [dir('walker', ['walker']), dir('weather', ['weather'])])), true);
  assert.equal(check(owners([], [dir('walker', ['walker', 'walker-git'])])), true);
  // An approval lets a directory claim another's name: a maintainer decides,
  // however the line is written.
  assert.equal(check(owners([sudo], [dir('walker', ['walker'])])), false);
  assert.equal(check(owners([{ ...sudo, pkgbase: 'weather' }], [dir('walker', ['walker'])])), false);
  // Another version, a file that does not parse, a new file, or no contents.
  assert.equal(check(JSON.stringify({ version: 3, approved: [], dirs: [] })), false);
  assert.equal(check('{"version":2,'), false);
  assert.equal(check(owners([], []), [...packageFiles, { ...file, status: 'added' }]), false);
  assert.equal(decide({ pr: mergeable(), files: [...packageFiles, file], vouchStatus: 'bot', repository }).enable, false);
});

test('auto-merge is withdrawn whenever a PR does not qualify', () => {
  const { withdraw } = require('../.github/scripts/auto-merge-pr.cjs');
  assert.equal(withdraw({ enable: false }), true);
  assert.equal(withdraw({ enable: true }), false);
  const text = readFileSync(join(__dirname, '../.github/workflows/auto-merge-pr.yml'), 'utf8');
  assert.match(text, /types: \[opened, reopened, synchronize,/);
  assert.match(text, /gh pr merge --disable-auto "\$PR" -R "\$GITHUB_REPOSITORY" \|\| \[\[ "\$\(armed\)" == false \]\]/);
});

test('auto-merge skips drafts and closed PRs, and arms every bot lane', () => {
  const check = pr => decide({ pr, files: packageFiles, vouchStatus: 'bot', repository }).enable;
  assert.equal(check(mergeable({ draft: true })), false);
  assert.equal(check(mergeable({ state: 'closed' })), false);
  // The bot lanes already enable their own auto-merge; agreeing is harmless.
  for (const ref of ['auto/sync-upstream-zed', 'auto/sync-rebuilds-walker', 'auto/track-branches-omarchy-dev-omarchy-settings-dev']) {
    assert.equal(check(mergeable({ head: { ref, repo: { full_name: repository } } })), true, ref);
  }
});

test('auto-merge decides without a write credential and arms with the merge App alone', () => {
  const text = readFileSync(join(__dirname, '../.github/workflows/auto-merge-pr.yml'), 'utf8');
  const job = name => text.split(new RegExp(`\\n  ${name}:\\n`))[1].split(/\n  [a-z-]+:\n/)[0];
  assert.match(text, /pull_request_target:/);
  assert.doesNotMatch(text, /PKGS_BOT_TOKEN|head\.sha \}\}|head\.ref \}\}|refs\/pull\//);
  // Edits to a PR's title or body must not keep cancelling a withdraw.
  assert.match(text, /\nconcurrency:\n  group: auto-merge-pr-[^\n]+\n  cancel-in-progress: false\n/);
  // Nothing third-party runs here: the vouch action installs an unpinned
  // Nushell, and author trust is read by auto-merge-pr.cjs instead.
  assert.doesNotMatch(text, /mitchellh|setup-nu/);
  // decide holds no environment and no secret, and checks out only the
  // default branch.
  const decideJob = job('decide');
  assert.match(decideJob, /ref: \$\{\{ github\.event\.repository\.default_branch \}\}/);
  assert.doesNotMatch(decideJob, /environment:|secrets\.(?!GITHUB_TOKEN)|create-github-app-token/);
  assert.match(decideJob, /\n    outputs:\n      action: \$\{\{ steps\.action\.outputs\.action \}\}\n    steps:/);
  // apply holds the merge App's key and runs only first-party actions and gh.
  // It decides again, live, from the event's PR, author trust included:
  // nothing but the action crosses from decide, so a stale decision arms
  // nothing the rule would not arm now.
  const apply = job('apply');
  assert.match(apply, /^    needs: decide\n    if: \$\{\{ needs\.decide\.outputs\.action == 'enable' \|\| needs\.decide\.outputs\.action == 'withdraw' \}\}\n/);
  assert.match(apply, /\n    environment:\n      name: bot-merge\n      deployment: false\n/);
  assert.match(apply, /private-key: \$\{\{ secrets\.PKGS_MERGE_APP_KEY \}\}/);
  assert.match(apply, /permission-contents: write\n +permission-pull-requests: write\n/);
  assert.doesNotMatch(apply, /mitchellh/);
  const uses = [...apply.matchAll(/uses: ([^@\s]+)@/g)].map(match => match[1]);
  assert.deepEqual(uses, ['actions/checkout', 'actions/github-script', 'actions/create-github-app-token']);
  assert.doesNotMatch(apply, /needs\.decide\.outputs\.(?!action)/);
  assert.doesNotMatch(text, /VOUCHED\.td/);
  assert.match(apply, /NUMBER: \$\{\{ github\.event\.pull_request\.number \|\| github\.event\.inputs\.pr \}\}/);
  assert.ok(apply.indexOf('github-script') < apply.indexOf('create-github-app-token'), 'decides before the token exists');
  assert.match(text, /types: \[opened, reopened, synchronize, ready_for_review, edited\]/);
  assert.doesNotMatch(text, /types: \[[^\]]*\b(?:labeled|unlabeled)\b/);
  assert.match(apply, /gh pr merge --auto "--\$METHOD" --match-head-commit "\$HEAD_SHA" "\$PR"/);
  assert.match(apply, /PR: \$\{\{ steps\.decide\.outputs\.number \}\}/);
  assert.match(apply, /\[\[ \$METHOD == merge \]\] \|\| METHOD=squash/);
  assert.doesNotMatch(text, /^ +(contents|pull-requests|actions): write$/m);
});

const { vouchedStatus, authorStatus, prNumber, planArms } = require('../.github/scripts/auto-merge-pr.cjs');

// The vouch action's rule, mitchellh/vouch v1.5.0 (vouch/lib.nu check-user):
// the first entry for the user decides, ignoring case; a bare name counts for
// every platform; another platform's entry does not count.
test('VOUCHED.td is read as the vouch action reads it', () => {
  const file = [
    '# Trust list', '', 'github:Alice', '-github:mallory spam', 'bob', 'gitlab:carol',
    '-github:dave first', 'github:dave later', '  github:erin  # details, not a comment',
    // vouch/file.nu: no inline comments, and only a space ends the handle.
    'github:gil#note', 'github:hal\treason', '-github:ivy#x', 'github:ivy', '  # github:jo',
  ].join('\n');
  const cases = { alice: 'vouched', ALICE: 'vouched', mallory: 'denounced', bob: 'vouched', carol: 'unknown',
    dave: 'denounced', erin: 'vouched', frank: 'unknown', 'github:alice': 'unknown',
    gil: 'unknown', 'gil#note': 'vouched', hal: 'unknown', ivy: 'vouched', jo: 'unknown' };
  for (const [login, status] of Object.entries(cases)) assert.equal(vouchedStatus(file, login), status, login);
  // The repository's own file parses: its first entry is vouched.
  const real = readFileSync(join(__dirname, '../.github/VOUCHED.td'), 'utf8');
  const first = real.split('\n').find(line => /^github:/.test(line)).slice('github:'.length);
  assert.equal(vouchedStatus(real, first), 'vouched');
});

test('author trust: bots, then write access, then VOUCHED.td, as vouch decides it', async () => {
  const github = permissions => ({ rest: { repos: { getCollaboratorPermissionLevel: async ({ username }) => {
    if (!(username in permissions)) throw Object.assign(new Error('404'), { status: 404 });
    return { data: { permission: permissions[username] } };
  } } } });
  const context = { repo: { owner: 'omacom', repo: 'omarchy-pkgs' } };
  const vouched = 'github:vic\n-github:den\n';
  const status = (login, permissions = {}) => authorStatus({ github: github(permissions), context, login, vouched });
  assert.equal(await status('omarchy-pkgs-sync[bot]'), 'bot');
  assert.equal(await status('ann', { ann: 'admin' }), 'collaborator');
  assert.equal(await status('wes', { wes: 'write' }), 'collaborator');
  assert.equal(await status('rea', { rea: 'read' }), 'unknown');
  assert.equal(await status('vic'), 'vouched');
  assert.equal(await status('den'), 'denounced');
  assert.equal(await status('den', { den: 'write' }), 'collaborator', 'vouch checks access before the file');
});

test('a transient permission error is retried and returns error instead of downgrading to unknown, while 404 falls through', async () => {
  const context = { repo: { owner: 'omacom', repo: 'omarchy-pkgs' } };
  const flaky = (statuses, permission = 'write') => {
    const seen = [];
    return { seen, github: { rest: { repos: { getCollaboratorPermissionLevel: async () => {
      const idx = seen.length;
      const status = statuses[idx];
      seen.push(idx >= statuses.length ? 'ok' : status);
      if (idx < statuses.length) {
        throw status === undefined ? new Error('ECONNRESET') : Object.assign(new Error(String(status)), { status });
      }
      return { data: { permission } };
    } } } } };
  };
  const waits = [];
  const wait = async ms => { waits.push(ms); };
  let f = flaky([503, 429, 403]);
  assert.equal(await authorStatus({ ...f, context, login: 'wes', vouched: '', wait }), 'collaborator');
  assert.deepEqual(waits, [1000, 2000, 4000]);
  f = flaky([404]);
  assert.equal(await authorStatus({ ...f, context, login: 'wes', vouched: 'github:wes', wait }), 'vouched');
  assert.equal(f.seen.length, 1);
  f = flaky([404]);
  assert.equal(await authorStatus({ ...f, context, login: 'stranger', vouched: '', wait }), 'unknown');
  assert.equal(f.seen.length, 1);
  for (const status of [500, 502, 429, 401, undefined]) {
    f = flaky(Array(6).fill(status));
    assert.equal(await authorStatus({ ...f, context, login: 'wes', vouched: '', wait }), 'error', String(status));
    assert.equal(f.seen.length, 6, `five retries then error (${status})`);
  }
  f = flaky([422]);
  assert.equal(await authorStatus({ ...f, context, login: 'wes', vouched: '', wait }), 'error');
  assert.equal(f.seen.length, 1, 'non-retryable 4xx fails immediately without falling through');
  for (const badPerm of [null, 'bogus']) {
    f = flaky([], badPerm);
    assert.equal(await authorStatus({ ...f, context, login: 'wes', vouched: '', wait }), 'error', String(badPerm));
    assert.equal(f.seen.length, 1, `malformed 200 permission (${badPerm}) returns error without falling through`);
  }
  f = flaky(Array(6).fill(503));
  assert.equal(await authorStatus({ ...f, context, login: 'mallory', vouched: '-github:mallory spam\n', wait }), 'denounced',
    'denounced users fail closed even on collaborator API failure');
  f = flaky(Array(6).fill(503));
  assert.equal(await authorStatus({ ...f, context, login: 'vic', vouched: 'github:vic\n', wait }), 'vouched',
    'vouched authors stay vouched even on collaborator API failure');
});

test('autoMerge arms qualifying bot PRs, disarms bot PRs after disqualifying pushes, and withdraws human PRs', async () => {
  const autoMerge = require('../.github/scripts/auto-merge-pr.cjs');
  const runCase = async ({ login = 'omarchy-pkgs-sync[bot]', ref = 'auto/sync-upstream-foo', baseRef = 'master', files, labels = [], failCompare = false }) => {
    const outputs = {};
    let permCalls = 0;
    const pr = {
      number: 42, state: 'open', draft: false, labels, user: { login },
      head: { ref, sha: sha('a'), repo: { full_name: 'omacom/omarchy-pkgs' } },
      base: { ref: baseRef, sha: sha('b'), repo: { default_branch: 'master' } },
      changed_files: files.length,
    };
    const github = { rest: {
      pulls: { get: async () => ({ data: pr }) },
      repos: {
        getCollaboratorPermissionLevel: async () => { permCalls++; return { data: { permission: 'write' } }; },
        compareCommitsWithBasehead: async () => {
          if (failCompare) throw Object.assign(new Error('503'), { status: 503 });
          return { data: { files } };
        },
      },
    } };
    const context = { repo: { owner: 'omacom', repo: 'omarchy-pkgs' }, payload: {} };
    const core = { info() {}, setOutput: (k, v) => { outputs[k] = v; } };
    await autoMerge({ github, context, core, number: 42 });
    return { outputs, permCalls };
  };

  const pkgOnly = [{ filename: 'pkgbuilds/foo/PKGBUILD', status: 'modified' }];
  const withBin = [...pkgOnly, { filename: 'bin/publish-artifact', status: 'modified' }];
  const withWorkflow = [...pkgOnly, { filename: '.github/workflows/publish.yml', status: 'modified' }];

  const botOk = await runCase({ files: pkgOnly });
  assert.equal(botOk.outputs.enable, 'true');
  assert.equal(botOk.outputs.withdraw, 'false');
  assert.equal(botOk.outputs.method, 'merge');
  assert.equal(botOk.permCalls, 0);

  // A collaborator pushing a tooling or workflow change onto an armed bot PR disarms it.
  for (const [label, opts] of [
    ['bin/ push', { files: withBin }],
    ['workflow push', { files: withWorkflow }],
    ['base edited to rc', { files: pkgOnly, baseRef: 'rc' }],
  ]) {
    const res = await runCase(opts);
    assert.equal(res.outputs.enable, 'false', label);
    assert.equal(res.outputs.withdraw, 'true', label);
    assert.equal(res.permCalls, 0, label);
  }

  // Human, collaborator, and vouched PRs (even with build-approved) never arm and withdraw any existing auto-merge.
  for (const [label, opts] of [
    ['human PR', { login: 'wes', ref: 'pkg-update', files: pkgOnly, failCompare: true }],
    ['build-approved human PR', { login: 'wes', ref: 'pkg-update', files: pkgOnly, labels: [{ name: 'build-approved' }], failCompare: true }],
  ]) {
    const res = await runCase(opts);
    assert.equal(res.outputs.enable, 'false', label);
    assert.equal(res.outputs.withdraw, 'true', label);
    assert.equal(res.permCalls, 0, label);
  }

  // planArms refuses non-bot PRs without calling the collaborator permission API.
  const humanPr = {
    number: 77, state: 'open', draft: false, merged_at: null, labels: [{ name: 'build-approved' }], user: { login: 'wes' },
    head: { ref: 'auto/sync-upstream-x', sha: sha('7'), repo: { full_name: 'omacom/omarchy-pkgs', owner: { login: 'omacom' } } },
    base: { ref: 'master', sha: sha('b'), repo: { default_branch: 'master' } },
    changed_files: 1, files: pkgOnly,
  };
  let planPermCalls = 0;
  const { github } = fakeGitHub({ 77: humanPr });
  github.rest.repos.getCollaboratorPermissionLevel = async () => { planPermCalls++; return { data: { permission: 'write' } }; };
  const context = { repo: { owner: 'omacom', repo: 'omarchy-pkgs' } };
  const plan = await planArms({ github, context, core: { info() {} }, groups: [{ branch: 'auto/sync-upstream-x' }] });
  assert.equal(plan.length, 1);
  assert.equal(plan[0].outcome, 'refused');
  assert.match(plan[0].reason, /author not eligible for auto-merge \(non-bot\)/);
  assert.equal(planPermCalls, 0);
});

test('a PR number is taken only as a person types it', () => {
  assert.equal(prNumber('3562'), 3562);
  assert.equal(prNumber(3562), 3562);
  for (const bad of ['1e2', '0x10', '07', ' 7', '7 ', '', undefined, '-1', '1.0', 'auto/sync-upstream-a']) {
    assert.throws(() => prNumber(bad), /not a PR number/, String(bad));
  }
});

// A fake GitHub for planArms: PRs by number, found by owner:branch and base.
function fakeGitHub(prs, { failCompare = [] } = {}) {
  const calls = [];
  const rest = {
    repos: {
      get: async () => ({ data: { default_branch: 'master' } }),
      getCollaboratorPermissionLevel: async () => { throw Object.assign(new Error('404'), { status: 404 }); },
    },
    pulls: {
      list: async query => {
        calls.push(query);
        const [owner, branch] = query.head.split(':');
        return { data: Object.values(prs).filter(pr => pr.head.repo.owner.login === owner && pr.head.ref === branch
          && pr.base.ref === query.base && pr.state === query.state).sort((a, b) => b.number - a.number).slice(0, query.per_page) };
      },
      get: async ({ pull_number }) => ({ data: prs[pull_number] }),
    },
  };
  // The diff is read by base...head SHA, never by PR number.
  rest.repos.compareCommitsWithBasehead = async ({ basehead }) => {
    const [base, head] = basehead.split('...');
    const pr = Object.values(prs).find(pr => pr.head.sha === head && pr.base.ref === base);
    if (failCompare.includes(pr.number)) throw new Error('503 Service Unavailable');
    return { data: { files: pr.files } };
  };
  return { calls, github: { rest } };
}

test('the arm plan judges each group PR by the auto-merge rule and never a fork or reviewed group', async () => {
  const pr = (number, branch, overrides = {}) => ({
    number, state: 'open', draft: false, merged_at: null, labels: [], user: { login: 'omarchy-pkgs-sync[bot]' },
    head: { ref: branch, sha: String(number % 10).repeat(40), repo: { full_name: 'omacom/omarchy-pkgs', owner: { login: 'omacom' } } },
    base: { ref: 'master', sha: 'b'.repeat(40), repo: { default_branch: 'master' } },
    changed_files: 1, files: [{ filename: `pkgbuilds/${branch.split('-').pop()}/PKGBUILD`, status: 'modified' }],
    ...overrides,
  });
  const { github, calls } = fakeGitHub({
    1: pr(1, 'auto/sync-upstream-a'),
    2: pr(2, 'auto/sync-upstream-b', { files: [{ filename: '.github/workflows/publish.yml', status: 'modified' }] }),
    3: pr(3, 'auto/sync-upstream-c', { merged_at: '2026-11-26T00:00:00Z', state: 'closed' }),
    4: pr(4, 'auto/sync-upstream-d', { state: 'closed' }),
    5: pr(5, 'auto/sync-upstream-e', { head: { ref: 'auto/sync-upstream-e', sha: 'f'.repeat(40),
      repo: { full_name: 'mallory/omarchy-pkgs', owner: { login: 'mallory' } } } }),
    6: pr(6, 'auto/sync-upstream-f', { draft: true }),
    7: pr(7, 'auto/sync-upstream-g'),
    // An older open PR and a newer closed one on the same branch: the open one counts.
    8: pr(8, 'auto/sync-upstream-h'),
    18: pr(18, 'auto/sync-upstream-h', { state: 'closed' }),
    9: pr(9, 'auto/sync-upstream-i'),
    10: pr(10, 'auto/sync-upstream-j', { files: Array.from({ length: 300 }, (_, i) => ({ filename: `pkgbuilds/p${i}/PKGBUILD`, status: 'modified' })), changed_files: 300 }),
  }, { failCompare: [9] });
  const groups = ['a', 'b', 'c', 'd', 'e', 'f'].map(x => ({ branch: `auto/sync-upstream-${x}` }))
    .concat([{ branch: 'auto/sync-upstream-g', review: true }], ['h', 'i', 'j'].map(x => ({ branch: `auto/sync-upstream-${x}` })));
  const context = { repo: { owner: 'omacom', repo: 'omarchy-pkgs' } };
  const plan = await planArms({ github, context, core: { info() {} }, groups });
  const brief = plan.map(({ branch, number, action, outcome, head_sha, method }) =>
    [branch.slice(-1), number, action || outcome, head_sha && head_sha[0], method]);
  assert.deepEqual(brief, [
    ['a', '1', 'enable', '1', 'merge'],
    ['b', '2', 'refused', undefined, undefined],
    ['c', '3', 'success', undefined, undefined],
    ['d', '4', 'closed', undefined, undefined],
    ['f', '6', 'refused', undefined, undefined],
    ['h', '8', 'enable', '8', 'merge'],
    ['i', '9', 'failure', undefined, undefined],
    ['j', '10', 'refused', undefined, undefined],
  ]);
  assert.match(plan[1].reason, /changes more than packages/);
  assert.equal(plan[4].reason, 'PR is a draft');
  assert.equal(plan[0].base, 'master');
  assert.match(plan[6].reason, /^lookup failed: 503/);
  assert.match(plan[7].reason, /300 or more files/);
  // Looked up by this repository's branch into the default branch, open
  // first; the reviewed group is not looked up at all.
  const looked = groups.filter(g => !g.review).map(g => `omacom:${g.branch}`);
  assert.deepEqual([...new Set(calls.map(call => call.head))], looked);
  assert.ok(calls.every(call => call.base === 'master'));
  assert.deepEqual(calls.filter(call => call.head === 'omacom:auto/sync-upstream-c').map(call => call.state), ['open', 'closed']);
});

// A fake gh for the close-superseded step: GitHub's answer to one branch's PR
// lookup, filtered as GitHub filters it, and a log of the PRs closed.
function closeSupersededGh(file, nodesFile, closedLog) {
  writeFileSync(file, `#!/usr/bin/env node
const fs = require('fs');
const { execFileSync } = require('node:child_process');
const args = process.argv.slice(2);
if (args[0] === 'pr' && args[1] === 'close') {
  if (!args[2]) process.exit(2);
  fs.appendFileSync(${JSON.stringify(closedLog)}, args[2] + '\\n');
} else {
  const param = name => args.find(arg => arg.startsWith(name + '=')).slice(name.length + 1);
  if (args.slice(0, 4).join(' ') !== 'api -X GET repos/omacom/omarchy-pkgs/pulls') process.exit(2);
  const prs = JSON.parse(fs.readFileSync(${JSON.stringify(nodesFile)}, 'utf8')).filter(pr =>
    param('state') === 'open' && pr.base === param('base') && param('head') === (pr.owner || 'omacom') + ':' + pr.branch);
  fs.appendFileSync(${JSON.stringify(nodesFile)} + '.lookups', param('head') + '\\n');
  if (prs.some(pr => pr.fail)) process.exit(1);
  process.stdout.write(execFileSync('jq', ['-r', args[args.indexOf('--jq') + 1]], { encoding: 'utf8', input: JSON.stringify(
    prs.map(pr => ({ number: pr.number, head: { sha: pr.sha, repo: { full_name: pr.repo || 'omacom/omarchy-pkgs' } } }))) }));
}
`, { mode: 0o755 });
}

test('close-superseded closes only superseded PRs and guards against errors and concurrent pushes', () => {
  const { execFileSync } = require('node:child_process');
  const { mkdtempSync, mkdirSync, writeFileSync, chmodSync, readFileSync: read, rmSync } = require('node:fs');
  const { tmpdir } = require('node:os');
  const prs = read(join(__dirname, '../.github/workflows/package-prs.yml'), 'utf8');
  const stepStart = prs.indexOf('- name: Close superseded PRs\n');
  assert.ok(stepStart > 0);
  const runMarker = '        run: |\n';
  const runStart = prs.indexOf(runMarker, stepStart);
  assert.ok(runStart > 0);
  const script = prs.slice(runStart + runMarker.length)
    .split('\n')
    .map(l => l.startsWith('          ') ? l.slice(10) : l)
    .join('\n');

  const root = mkdtempSync(join(tmpdir(), 'close-superseded-'));
  try {
    const remote = join(root, 'remote.git');
    const work = join(root, 'work');
    const bin = join(root, 'bin');
    const closedLog = join(root, 'closed.log');
    mkdirSync(bin);
    const git = (cwd, args) => execFileSync('git', args, {
      cwd,
      encoding: 'utf8',
      env: { ...process.env, GIT_AUTHOR_NAME: 't', GIT_AUTHOR_EMAIL: 't@t', GIT_COMMITTER_NAME: 't', GIT_COMMITTER_EMAIL: 't@t' },
    }).trim();

    git(root, ['init', '--bare', '-b', 'master', remote]);
    git(root, ['clone', remote, work]);
    writeFileSync(join(work, 'a.txt'), 'v1\n');
    writeFileSync(join(work, 'b.txt'), 'v1\n');
    writeFileSync(join(work, 'c.txt'), 'v1\n');
    git(work, ['add', '.']);
    git(work, ['commit', '-m', 'base']);
    git(work, ['push', 'origin', 'master']);

    const makeBranch = (name, file, content) => {
      git(work, ['checkout', '-b', name, 'origin/master']);
      writeFileSync(join(work, file), content);
      git(work, ['add', file]);
      git(work, ['commit', '-m', name]);
      const sha = git(work, ['rev-parse', 'HEAD']);
      git(work, ['push', 'origin', name]);
      return sha;
    };

    const shaLanded = makeBranch('auto/sync-upstream-landed', 'a.txt', 'v2\n');
    const shaValid = makeBranch('auto/sync-upstream-valid', 'b.txt', 'v2\n');
    const shaConflict = makeBranch('auto/sync-upstream-conflict', 'c.txt', 'branch-v2\n');
    const shaMoved = makeBranch('auto/sync-upstream-moved', 'a.txt', 'v2\n');
    const shaMergeErr = makeBranch('auto/sync-upstream-mergeerr', 'b.txt', 'v3\n');
    const shaApiErr = makeBranch('auto/sync-upstream-apierr', 'a.txt', 'v3\n');
    const shaRefreshed = makeBranch('auto/sync-upstream-refreshed', 'a.txt', 'v4\n');
    const shaRetargeted = makeBranch('auto/sync-upstream-retargeted', 'a.txt', 'v5\n');
    const shaBatch = makeBranch('auto/sync-upstream', 'b.txt', 'v6\n');
    const shaNeighbour = makeBranch('auto/sync-upstreams-zed', 'a.txt', 'v6\n');

    git(work, ['checkout', 'master']);
    writeFileSync(join(work, 'a.txt'), 'v2\n');
    writeFileSync(join(work, 'c.txt'), 'master-v2\n');
    git(work, ['add', 'a.txt', 'c.txt']);
    git(work, ['commit', '-m', 'master moves on']);
    git(work, ['push', 'origin', 'master']);

    const moved = '1'.repeat(40);
    writeFileSync(join(root, 'nodes.json'), JSON.stringify([
      { number: 10, branch: 'auto/sync-upstream-landed', base: 'master', sha: shaLanded },
      { number: 11, branch: 'auto/sync-upstream-valid', base: 'master', sha: shaValid },
      { number: 12, branch: 'auto/sync-upstream-conflict', base: 'master', sha: shaConflict },
      { number: 13, branch: 'auto/sync-upstream-moved', base: 'master', sha: moved },
      { number: 14, branch: 'auto/sync-upstream-apierr', base: 'master', sha: shaApiErr, fail: true },
      { number: 15, branch: 'auto/sync-upstream-mergeerr', base: 'master', sha: shaMergeErr },
      { number: 16, branch: 'auto/sync-upstream-landed', base: 'master', sha: shaLanded, owner: 'fork', repo: 'fork/omarchy-pkgs' },
      { number: 17, branch: 'auto/sync-upstream-landed', base: 'master', sha: shaLanded, repo: 'omacom/omarchy-pkgs-fork' },
      { number: 18, branch: 'auto/sync-upstream-refreshed', base: 'master', sha: shaRefreshed },
      { number: 20, branch: 'auto/sync-upstream-retargeted', base: 'rc', sha: shaRetargeted },
      { number: 21, branch: 'auto/sync-upstream', base: 'master', sha: shaBatch },
      { number: 22, branch: 'auto/sync-upstreams-zed', base: 'master', sha: shaNeighbour },
    ]));

    // Wrap git to inject a status-128 merge-tree error for shaMergeErr only.
    const realGit = execFileSync('which', ['git'], { encoding: 'utf8' }).trim();
    const gitStub = `#!/bin/bash
[[ "$1" == "for-each-ref" && -n "$FAIL_REFS" ]] && exit 128
if [[ "$1" == "merge-tree" ]]; then
  [[ "\${*: -1}" == "${shaMergeErr}" ]] && exit 128
fi
exec "${realGit}" "$@"
`;
    writeFileSync(join(bin, 'git'), gitStub);
    chmodSync(join(bin, 'git'), 0o755);

    closeSupersededGh(join(bin, 'gh'), join(root, 'nodes.json'), closedLog);

    // The runner's own shell for a step without shell:, bash -e.
    const run = env => execFileSync('bash', ['-e', '-c', script], {
      cwd: work,
      env: {
        ...process.env,
        PATH: `${bin}:${process.env.PATH}`,
        GITHUB_REPOSITORY: 'omacom/omarchy-pkgs',
        GROUPS_JSON: JSON.stringify([{ branch: 'auto/sync-upstream-refreshed' }]),
        PREFIX: 'auto/sync-upstream',
        DEFAULT_BRANCH: 'master',
        ...env,
      },
    });
    run({});

    const closed = read(closedLog, 'utf8').trim().split('\n');
    assert.deepEqual(closed.sort(), ['10', '12', '21']);
    // GitHub is asked only about overtaken branches, never a valid one.
    const lookups = read(join(root, 'nodes.json.lookups'), 'utf8').trim().split('\n');
    assert.deepEqual(lookups.sort(), ['', '-apierr', '-conflict', '-landed', '-moved', '-retargeted']
      .map(suffix => `omacom:auto/sync-upstream${suffix}`));
    assert.throws(() => run({ FAIL_REFS: '1' }), 'an unreadable branch list fails the step');
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test('close-superseded isolates five-minute and hourly prefixes so neither closes the other\x27s PRs', () => {
  const { execFileSync } = require('node:child_process');
  const { mkdtempSync, mkdirSync, writeFileSync, readFileSync: read, existsSync: exists, rmSync } = require('node:fs');
  const { tmpdir } = require('node:os');
  const prs = read(join(__dirname, '../.github/workflows/package-prs.yml'), 'utf8');
  const stepStart = prs.indexOf('- name: Close superseded PRs\n');
  assert.ok(stepStart > 0);
  const runMarker = '        run: |\n';
  const runStart = prs.indexOf(runMarker, stepStart);
  assert.ok(runStart > 0);
  const script = prs.slice(runStart + runMarker.length)
    .split('\n')
    .map(l => l.startsWith('          ') ? l.slice(10) : l)
    .join('\n');

  const root = mkdtempSync(join(tmpdir(), 'close-superseded-scope-'));
  try {
    const remote = join(root, 'remote.git');
    const work = join(root, 'work');
    const bin = join(root, 'bin');
    mkdirSync(bin);
    const git = (cwd, args) => execFileSync('git', args, {
      cwd,
      encoding: 'utf8',
      env: { ...process.env, GIT_AUTHOR_NAME: 't', GIT_AUTHOR_EMAIL: 't@t', GIT_COMMITTER_NAME: 't', GIT_COMMITTER_EMAIL: 't@t' },
    }).trim();

    git(root, ['init', '--bare', '-b', 'master', remote]);
    git(root, ['clone', remote, work]);
    writeFileSync(join(work, 'dev.txt'), 'v1\n');
    writeFileSync(join(work, 'hourly.txt'), 'v1\n');
    git(work, ['add', '.']);
    git(work, ['commit', '-m', 'base']);
    git(work, ['push', 'origin', 'master']);

    const makeBranch = (name, file, content) => {
      git(work, ['checkout', '-b', name, 'origin/master']);
      writeFileSync(join(work, file), content);
      git(work, ['add', file]);
      git(work, ['commit', '-m', name]);
      const sha = git(work, ['rev-parse', 'HEAD']);
      git(work, ['push', 'origin', name]);
      return sha;
    };

    const shaFiveMinConflict = makeBranch('auto/sync-five-minute-omarchy-dev-omarchy-settings-dev', 'dev.txt', 'pr-v2\n');
    const shaLegacyFiveMinLanded = makeBranch('auto/track-branches-omarchy-dev-omarchy-settings-dev', 'dev.txt', 'master-v2\n');
    const shaLegacyFiveMinPending = makeBranch('auto/track-branches-legacy-pending', 'pending.txt', 'pending-v1\n');
    const shaHourlyConflict = makeBranch('auto/track-branches-perplexity', 'hourly.txt', 'pr-v2\n');
    const shaHourlyLanded = makeBranch('auto/track-branches-rawmakase-bin', 'hourly.txt', 'master-v2\n');
    const shaBatch = makeBranch('auto/track-branches', 'hourly.txt', 'pr-v3\n');
    const shaSixHourlyConflict = makeBranch('auto/sync-upstream-zed', 'hourly.txt', 'pr-v2\n');

    git(work, ['checkout', 'master']);
    writeFileSync(join(work, 'dev.txt'), 'master-v2\n');
    writeFileSync(join(work, 'hourly.txt'), 'master-v2\n');
    git(work, ['add', '.']);
    git(work, ['commit', '-m', 'master advances']);
    git(work, ['push', 'origin', 'master']);

    writeFileSync(join(root, 'nodes.json'), JSON.stringify([
      { number: 201, branch: 'auto/sync-five-minute-omarchy-dev-omarchy-settings-dev', base: 'master', sha: shaFiveMinConflict },
      { number: 202, branch: 'auto/track-branches-perplexity', base: 'master', sha: shaHourlyConflict },
      { number: 203, branch: 'auto/track-branches-rawmakase-bin', base: 'master', sha: shaHourlyLanded },
      { number: 204, branch: 'auto/track-branches', base: 'master', sha: shaBatch },
      { number: 205, branch: 'auto/sync-upstream-zed', base: 'master', sha: shaSixHourlyConflict },
      { number: 206, branch: 'auto/track-branches-omarchy-dev-omarchy-settings-dev', base: 'master', sha: shaLegacyFiveMinLanded },
      { number: 207, branch: 'auto/track-branches-legacy-pending', base: 'master', sha: shaLegacyFiveMinPending },
    ]));

    let runIndex = 0;
    const runWithPrefix = (prefix, groupsJson = '[]') => {
      const closedLog = join(root, `closed-${++runIndex}.log`);
      closeSupersededGh(join(bin, 'gh'), join(root, 'nodes.json'), closedLog);
      execFileSync('bash', ['-euo', 'pipefail', '-c', script], {
        cwd: work,
        env: {
          ...process.env,
          PATH: `${bin}:${process.env.PATH}`,
          GITHUB_REPOSITORY: 'omacom/omarchy-pkgs',
          GROUPS_JSON: groupsJson,
          PREFIX: prefix,
          DEFAULT_BRANCH: 'master',
        },
      });
      return exists(closedLog) ? read(closedLog, 'utf8').trim().split('\n').sort() : [];
    };

    // Five-minute run with no updates closes ONLY five-minute PR #201; never hourly #202/#203/#204 or six-hourly #205.
    assert.deepEqual(runWithPrefix('auto/sync-five-minute'), ['201']);
    // Hourly run with no updates closes hourly PRs #202/#203/#204 plus any already-landed legacy
    // auto/track-branches-omarchy-dev-omarchy-settings-dev PR #206, never five-minute #201 or six-hourly #205.
    assert.deepEqual(runWithPrefix('auto/track-branches'), ['202', '203', '204', '206']);
    // A refreshed PR in GROUPS_JSON is never closed even under its own prefix.
    assert.deepEqual(
      runWithPrefix('auto/sync-five-minute', JSON.stringify([{ branch: 'auto/sync-five-minute-omarchy-dev-omarchy-settings-dev', packages: 'omarchy-dev omarchy-settings-dev' }])),
      [],
    );
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test('check-shadowed and test workflows cancel superseded PR runs without paths filters', () => {
  const wf = readFileSync(join(__dirname, '../.github/workflows/check-shadowed.yml'), 'utf8');
  const onBlock = wf.split('\njobs:\n')[0];
  assert.doesNotMatch(onBlock, /^ +paths:/m);
  assert.match(onBlock, /concurrency:\n  group: check-shadowed-\$\{\{ github\.event\.pull_request\.number \|\| github\.run_id \}\}\n  cancel-in-progress: \$\{\{ github\.event_name == 'pull_request' \}\}/);
  assert.match(wf, /helpers\/message-helpers\.sh\|helpers\/paths\.sh\|helpers\/package-metadata\.sh/);
  assert.doesNotMatch(wf, /release\/shadowed-packages\.txt helpers /);

  const testWf = readFileSync(join(__dirname, '../.github/workflows/test.yml'), 'utf8');
  const testHeader = testWf.split('\njobs:\n')[0];
  assert.match(testHeader, /concurrency:\n  group: test-\$\{\{ github\.event\.pull_request\.number \|\| github\.run_id \}\}\n  cancel-in-progress: \$\{\{ github\.event_name == 'pull_request' \}\}/);
});
test('publish.yml renders PR comments as Markdown tables for sources and slots', () => {
  const { execFileSync } = require('node:child_process');
  const wf = readFileSync(join(__dirname, '../.github/workflows/publish.yml'), 'utf8');
  const start = wf.indexOf('      - name: Render\n');
  assert.ok(start > 0);
  const marker = "jq -r --arg outcome \"${{ needs.publish.result }}\" '\n";
  const jqStart = wf.indexOf(marker, start);
  assert.ok(jqStart > 0);
  const jqEnd = wf.indexOf("\n          ' publish-record.json > comment.md", jqStart);
  assert.ok(jqEnd > jqStart);
  const filter = wf.slice(jqStart + marker.length, jqEnd).replaceAll("'\"'\"'", "'");

  const render = (record, outcome = 'success') =>
    execFileSync('jq', ['-r', '--arg', 'outcome', outcome, filter], {
      input: JSON.stringify(record),
      encoding: 'utf8',
    });

  // 1. All skipped: groups identical-status arches onto one row
  const skipped = render({
    target: 'live', commit: '86c5371abcdef', run: 'https://example.test/run/1',
    plan: [], slots: [],
    sources: [
      { package: 'amp-desktop-bin', arch: 'x86_64', source: 'already-published' },
      { package: 'amp-desktop-bin', arch: 'aarch64', source: 'already-published' },
      { package: 'bambustudio-bin', arch: 'x86_64', source: 'already-published' },
    ],
  });
  assert.match(skipped, /\| Package \| Arch \| Status \|/);
  assert.match(skipped, /\| `amp-desktop-bin` \| `aarch64`, `x86_64` \| already published \(skipped\) \|/);
  assert.match(skipped, /_Nothing to publish: already at master's version everywhere\._/);

  // 2. Published with mixed statuses + slots table
  const published = render({
    target: 'live', commit: '1234567abcdef', run: 'https://example.test/run/2',
    plan: [{ package: 'notion-desktop', arch: 'x86_64', channels: 'edge', publish_arches: 'x86_64' }],
    sources: [
      { package: 'notion-desktop', arch: 'x86_64', source: 'pr-artifact' },
      { package: 'notion-desktop', arch: 'aarch64', source: 'rebuild' },
    ],
    slots: [
      { mirror: 'edge', arch: 'x86_64', status: 'published', packages: ['notion-desktop-7.45.2-2-x86_64.pkg.tar.zst', 'notion-desktop-debug-7.45.2-2-x86_64.pkg.tar.zst'] },
    ],
  });
  assert.match(published, /\| `notion-desktop` \| `x86_64` \| PR artifact \|/);
  assert.match(published, /\| `notion-desktop` \| `aarch64` \| rebuilt at merge \|/);
  assert.match(published, /\| Channel \| Status \| Packages \|/);
  assert.match(published, /\| `edge\/x86_64` \| published \| `notion-desktop-7\.45\.2-2-x86_64\.pkg\.tar\.zst` \|/);
  assert.doesNotMatch(published, /-debug-/);

  // 3. Failure state
  const failed = render({
    target: 'live', commit: '9999999abcdef', run: 'https://example.test/run/3',
    plan: [], slots: [],
    sources: [{ package: 'foo', arch: 'x86_64', source: 'build-failed' }],
  }, 'failure');
  assert.match(failed, /### Publish FAILED → \*\*live\*\*/);
  assert.match(failed, /\| `foo` \| `x86_64` \| \*\*build-failed\*\* \|/);
  assert.match(failed, /_A build failed, so no channel was touched\._/);
});

test('should-push-pr.sh skips unchanged PRs and human WIP fixes while refreshing real updates and conflicts', () => {
  const { execFileSync } = require('node:child_process');
  const { mkdtempSync, mkdirSync, writeFileSync, chmodSync, rmSync } = require('node:fs');
  const { tmpdir } = require('node:os');
  const script = join(__dirname, '../.github/scripts/should-push-pr.sh');

  // Verify package-prs.yml wires the step with the App token and gates hold/pr on push == true.
  const prs = readFileSync(join(__dirname, '../.github/workflows/package-prs.yml'), 'utf8');
  assert.match(prs, /- name: Check whether the PR needs an update\n +id: should_push\n/);
  assert.match(prs, /\.github\/scripts\/should-push-pr\.sh "\$BRANCH" "\$\{packages\[@\]\}"/);
  assert.match(prs, /steps\.should_push\.outputs\.push == 'true' && matrix\.group\.review == true/);
  assert.match(prs, /steps\.should_push\.outputs\.push == 'true' && steps\.hold\.outcome != 'failure'/);

  const root = mkdtempSync(join(tmpdir(), 'should-push-'));
  try {
    const remote = join(root, 'remote.git');
    const work = join(root, 'work');
    const bin = join(root, 'bin');
    mkdirSync(bin);
    const git = (cwd, args) => execFileSync('git', args, {
      cwd,
      encoding: 'utf8',
      env: { ...process.env, GIT_AUTHOR_NAME: 't', GIT_AUTHOR_EMAIL: 't@t', GIT_COMMITTER_NAME: 't', GIT_COMMITTER_EMAIL: 't@t' },
    }).trim();

    git(root, ['init', '--bare', '-b', 'master', remote]);
    git(root, ['clone', remote, work]);
    mkdirSync(join(work, 'pkgbuilds/demo/.omarchy'), { recursive: true });
    writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), 'pkgname=demo\npkgver=1.0\npkgrel=1\n');
    writeFileSync(join(work, 'pkgbuilds/demo/.omarchy/package.json'), '{"source":"local"}\n');
    git(work, ['add', '.']);
    git(work, ['commit', '-m', 'base']);
    git(work, ['push', 'origin', 'master']);

    // Create existing bot PR branch with pkgver=2.0
    git(work, ['checkout', '-b', 'auto/sync-upstream-demo', 'origin/master']);
    writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), 'pkgname=demo\npkgver=2.0\npkgrel=1\n_build=1\n');
    git(work, ['add', '.']);
    git(work, ['commit', '-m', 'bot bump 2.0']);
    const botOid = git(work, ['rev-parse', 'HEAD']);
    git(work, ['push', 'origin', 'auto/sync-upstream-demo']);

    // Create branch with human WIP fix commit on top of bot commit at pkgver=2.0
    git(work, ['checkout', '-b', 'auto/sync-upstream-human', 'auto/sync-upstream-demo']);
    writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), 'pkgname=demo\npkgver=2.0\npkgrel=1\n_build=1\n# human fix\n');
    git(work, ['add', '.']);
    git(work, ['commit', '-m', 'human fix']);
    git(work, ['push', 'origin', 'auto/sync-upstream-human']);

    // Return to master and apply sync output (pkgver=2.0, _build=1) to working tree
    git(work, ['checkout', 'master']);
    writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), 'pkgname=demo\npkgver=2.0\npkgrel=1\n_build=1\n');

    const recentDate = new Date(Date.now() - 3600 * 1000).toISOString();
    const staleDate = new Date(Date.now() - 8 * 86400 * 1000).toISOString();

    const ghStub = `#!/bin/bash
set -euo pipefail
if [[ "$1" == "api" && "$2" == repos/*/compare/* ]]; then
  # GitHub's compare status, from the test's own repository.
  range=\${2##*/}; base=\${range%...*}; head=\${range#*...}
  [[ -z "\${STUB_COMPARE_FAIL:-}" ]] || exit 1
  if git merge-base --is-ancestor "$base" "$head"; then echo ahead; else echo behind; fi
elif [[ "$1" == "api" && "$*" == *state=closed* ]]; then
  [[ "\${STUB_CLOSED:-}" != fail ]] || exit 1
  printf '%s' "\${STUB_CLOSED:-[]}" | jq -r "\${*: -1}"
elif [[ "$1" == "api" ]]; then
  echo "$STUB_PR"
elif [[ "$1" == "pr" && "$2" == "view" && -n "\${STUB_VIEW:-}" ]]; then
  printf '%s' "$STUB_VIEW" | jq -r "\${*: -1}"
elif [[ "$1" == "pr" && "$2" == "view" ]]; then
  printf "%s|%s|%s|%s|%s|%s|%s\n" "$STUB_MERGEABLE" "$STUB_COMMITS" "$STUB_FIRST_OID" "$STUB_TIP_OID" "$STUB_AUTHOR" "$STUB_DATE" "$STUB_CHECKS"
fi
`;
    writeFileSync(join(bin, 'gh'), ghStub);
    chmodSync(join(bin, 'gh'), 0o755);

    const run = (branch, env) => {
      const out = execFileSync('bash', [script, branch, 'demo'], {
        cwd: work,
        encoding: 'utf8',
        env: {
          ...process.env,
          PATH: `${bin}:${process.env.PATH}`,
          GITHUB_REPOSITORY: 'omacom/omarchy-pkgs',
          DEFAULT_BRANCH: 'master',
          STUB_FIRST_OID: botOid,
          STUB_TIP_OID: botOid,
          STUB_DATE: recentDate,
          STUB_CHECKS: 'SETTLED',
          ...env,
        },
      });
      return Object.fromEntries(out.trim().split('\n').map(l => l.split('=')));
    };

    // 1. No open PR -> push=true (new)
    assert.deepEqual(run('auto/sync-upstream-demo', { STUB_PR: '', STUB_MERGEABLE: '', STUB_COMMITS: '0', STUB_AUTHOR: '' }),
      { push: 'true', pr: '', reason: 'new' });

    // 1b. The branch's PR merges after this run checked master out: no open PR is left.
    const none = { STUB_PR: '', STUB_MERGEABLE: '', STUB_COMMITS: '0', STUB_AUTHOR: '' };
    const closed = (sha, merged_at = recentDate) => ({ ...none, STUB_CLOSED: JSON.stringify([{ merged_at, merge_commit_sha: sha }]) });
    const runOid = git(work, ['rev-parse', 'HEAD']);
    git(work, ['checkout', '-q', '-f', '--detach', runOid]);
    git(work, ['merge', '-q', '--no-ff', '-m', 'merge the bump', botOid]);
    const mergeOid = git(work, ['rev-parse', 'HEAD']);
    // Not on master: GitHub may serve a master older than the merge it reports.
    git(work, ['push', '-q', 'origin', 'HEAD:refs/heads/merged']);
    const apply = (oid, build) => {
      git(work, ['checkout', '-q', '-f', '--detach', oid]);
      writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), `pkgname=demo\npkgver=2.0\npkgrel=1\n_build=${build}\n`);
    };
    const push = env => run('auto/sync-upstream-demo', env);
    apply(runOid, 1);
    assert.deepEqual(push(closed(mergeOid)), { push: 'false', pr: '', reason: 'landed' });
    // A newer update than the one that merged still opens, as does one whose PR was closed unmerged.
    assert.deepEqual(push(closed(mergeOid, null)), { push: 'true', pr: '', reason: 'new' });
    apply(runOid, 2);
    assert.deepEqual(push(closed(mergeOid)), { push: 'true', pr: '', reason: 'new' });
    // The bump merged and master reverted it since: the same files are an update again.
    apply(mergeOid, 0);
    git(work, ['commit', '-q', '-a', '-m', 'revert the bump']);
    apply(git(work, ['rev-parse', 'HEAD']), 1);
    assert.deepEqual(push(closed(mergeOid)), { push: 'true', pr: '', reason: 'new' });
    apply(runOid, 1);
    // A lookup, a merge commit or a comparison GitHub does not serve stops the push.
    assert.throws(() => push({ ...closed(mergeOid), STUB_COMPARE_FAIL: '1' }));
    assert.throws(() => push({ ...none, STUB_CLOSED: 'fail' }));
    assert.throws(() => push(closed('deadbeefdeadbeefdeadbeefdeadbeefdeadbeef')));
    git(work, ['checkout', '-q', '-f', 'master']);
    writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), 'pkgname=demo\npkgver=2.0\npkgrel=1\n_build=1\n');

    // 2. Open PR with identical package files and settled checks -> push=false (unchanged)
    assert.deepEqual(run('auto/sync-upstream-demo', { STUB_PR: '42', STUB_MERGEABLE: 'MERGEABLE', STUB_COMMITS: '1', STUB_AUTHOR: 'omarchy-pkgs-sync' }),
      { push: 'false', pr: '42', reason: 'unchanged' });

    // 3. Transient check failure or missing checks -> push=true (transient-check)
    assert.deepEqual(run('auto/sync-upstream-demo', { STUB_PR: '42', STUB_MERGEABLE: 'MERGEABLE', STUB_COMMITS: '1', STUB_AUTHOR: 'omarchy-pkgs-sync', STUB_CHECKS: 'TRANSIENT' }),
      { push: 'true', pr: '42', reason: 'transient-check' });
    assert.deepEqual(run('auto/sync-upstream-demo', { STUB_PR: '42', STUB_MERGEABLE: 'MERGEABLE', STUB_COMMITS: '1', STUB_AUTHOR: 'omarchy-pkgs-sync', STUB_CHECKS: 'NONE' }),
      { push: 'true', pr: '42', reason: 'transient-check' });

    // 4. Stale PR (>= 7 days old) -> push=true (stale-retry)
    assert.deepEqual(run('auto/sync-upstream-demo', { STUB_PR: '42', STUB_MERGEABLE: 'MERGEABLE', STUB_COMMITS: '1', STUB_AUTHOR: 'omarchy-pkgs-sync', STUB_DATE: staleDate }),
      { push: 'true', pr: '42', reason: 'stale-retry' });

    // 4b. Empty commit author login does not shift date or check_state fields
    assert.deepEqual(run('auto/sync-upstream-demo', { STUB_PR: '42', STUB_MERGEABLE: 'MERGEABLE', STUB_COMMITS: '1', STUB_AUTHOR: '', STUB_CHECKS: 'TRANSIENT' }),
      { push: 'true', pr: '42', reason: 'transient-check' });
    assert.deepEqual(run('auto/sync-upstream-demo', { STUB_PR: '42', STUB_MERGEABLE: 'MERGEABLE', STUB_COMMITS: '1', STUB_AUTHOR: '', STUB_DATE: staleDate, STUB_CHECKS: 'SETTLED' }),
      { push: 'true', pr: '42', reason: 'stale-retry' });

    // 5. Conflicting bot PR -> push=true (conflict)
    assert.deepEqual(run('auto/sync-upstream-demo', { STUB_PR: '42', STUB_MERGEABLE: 'CONFLICTING', STUB_COMMITS: '1', STUB_AUTHOR: 'omarchy-pkgs-sync' }),
      { push: 'true', pr: '42', reason: 'conflict' });

    // 6. Human WIP fix pushed onto branch (even if conflicting) while bot's base commit matches -> push=false (human-commit)
    assert.deepEqual(run('auto/sync-upstream-human', { STUB_PR: '43', STUB_MERGEABLE: 'CONFLICTING', STUB_COMMITS: '2', STUB_AUTHOR: 'emirb' }),
      { push: 'false', pr: '43', reason: 'human-commit' });

    // 6b. Maintainer commit with unlinked git email (empty login) or unfetchable base commit still protects the branch
    assert.deepEqual(run('auto/sync-upstream-human', { STUB_PR: '43', STUB_MERGEABLE: 'CONFLICTING', STUB_COMMITS: '2', STUB_AUTHOR: '' }),
      { push: 'false', pr: '43', reason: 'human-commit' });
    assert.deepEqual(run('auto/sync-upstream-human', { STUB_PR: '43', STUB_MERGEABLE: 'CONFLICTING', STUB_COMMITS: '2', STUB_AUTHOR: 'emirb', STUB_FIRST_OID: 'deadbeefdeadbeefdeadbeefdeadbeefdeadbeef' }),
      { push: 'false', pr: '43', reason: 'human-commit' });

    // 6c. New untracked file under pkgbuilds/<pkg>/ counts as an update when absent on PR,
    // and as unchanged when the PR branch already committed that exact file.
    writeFileSync(join(work, 'pkgbuilds/demo/new.patch'), 'diff\n');
    assert.deepEqual(run('auto/sync-upstream-demo', { STUB_PR: '42', STUB_MERGEABLE: 'MERGEABLE', STUB_COMMITS: '1', STUB_AUTHOR: 'omarchy-pkgs-sync' }),
      { push: 'true', pr: '42', reason: 'updated' });
    git(work, ['checkout', '--', 'pkgbuilds/demo/PKGBUILD']);
    git(work, ['checkout', '-b', 'auto/sync-upstream-added', 'auto/sync-upstream-demo']);
    git(work, ['add', 'pkgbuilds/demo/new.patch']);
    git(work, ['commit', '-m', 'bot adds new.patch']);
    const addedOid = git(work, ['rev-parse', 'HEAD']);
    git(work, ['push', 'origin', 'auto/sync-upstream-added']);
    git(work, ['checkout', 'master']);
    writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), 'pkgname=demo\npkgver=2.0\npkgrel=1\n_build=1\n');
    writeFileSync(join(work, 'pkgbuilds/demo/new.patch'), 'diff\n');
    assert.deepEqual(run('auto/sync-upstream-added', { STUB_PR: '44', STUB_MERGEABLE: 'MERGEABLE', STUB_COMMITS: '1', STUB_FIRST_OID: addedOid, STUB_TIP_OID: addedOid, STUB_AUTHOR: 'omarchy-pkgs-sync' }),
      { push: 'false', pr: '44', reason: 'unchanged' });
    rmSync(join(work, 'pkgbuilds/demo/new.patch'));

    // 7. Same pkgver but revision (_build) changed -> diff vs bot's first commit -> push=true (updated)
    writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), 'pkgname=demo\npkgver=2.0\npkgrel=1\n_build=2\n');
    assert.deepEqual(run('auto/sync-upstream-human', { STUB_PR: '43', STUB_MERGEABLE: 'MERGEABLE', STUB_COMMITS: '2', STUB_AUTHOR: 'emirb' }),
      { push: 'true', pr: '43', reason: 'updated' });

    // 7b. In the five-minute lane, a newer update waits for the open PR's build while it can still turn green.
    const lane = branch => (...rollup) => run(branch, { STUB_PR: '42', STUB_VIEW: JSON.stringify({
      mergeable: 'MERGEABLE',
      commits: [{ oid: botOid, authors: [{ login: 'omarchy-pkgs-sync' }], committedDate: recentDate }],
      statusCheckRollup: rollup,
    }) });
    const checks = lane('auto/sync-five-minute-demo');
    const check = (status, conclusion = '', workflowName = 'Build changed packages') => ({ status, conclusion, workflowName });
    const updated = { push: 'true', pr: '42', reason: 'updated' };
    const building = { push: 'false', pr: '42', reason: 'building' };
    assert.deepEqual(checks(check('COMPLETED', 'SUCCESS'), check('IN_PROGRESS')), building);
    assert.deepEqual(checks(check('QUEUED')), building);
    assert.deepEqual(checks(check('COMPLETED', 'SUCCESS'), check('COMPLETED', 'SKIPPED')), updated);
    assert.deepEqual(checks(check('IN_PROGRESS'), check('COMPLETED', 'FAILURE')), updated);
    assert.deepEqual(checks(check('IN_PROGRESS'), check('COMPLETED', 'CANCELLED')), updated);
    // A review bot is no build, and a PR with no checks has none to wait for.
    assert.deepEqual(checks(check('COMPLETED', 'SUCCESS'), check('IN_PROGRESS', '', '')), updated);
    assert.deepEqual(checks(), updated);
    // Other lanes push over a running build.
    assert.deepEqual(lane('auto/sync-rebuilds-demo')(check('IN_PROGRESS')), updated);
    // The same files are still unchanged while they build.
    writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), 'pkgname=demo\npkgver=2.0\npkgrel=1\n_build=1\n');
    assert.deepEqual(checks(check('IN_PROGRESS')), { push: 'false', pr: '42', reason: 'unchanged' });

    // 8. Master recipe fix changes pkgbuilds/demo/PKGBUILD -> diff vs FETCH_HEAD -> push=true (updated)
    writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), 'pkgname=demo\npkgver=2.0\npkgrel=1\n_build=1\ndepends=(gtk4-layer-shell)\n');
    assert.deepEqual(run('auto/sync-upstream-demo', { STUB_PR: '42', STUB_MERGEABLE: 'MERGEABLE', STUB_COMMITS: '1', STUB_AUTHOR: 'omarchy-pkgs-sync' }),
      { push: 'true', pr: '42', reason: 'updated' });

    // 9. auto/sync-rebuilds-* retries simulate-only failures after SIMULATE_RETRY_AFTER_SECONDS (30m)
    //    so PRs that raced ahead of sibling soname rebuilds do not wait 7 days, while real build
    //    failures, non-rebuild lanes, and still-running workflows stay unchanged.
    writeFileSync(join(work, 'pkgbuilds/demo/PKGBUILD'), 'pkgname=demo\npkgver=2.0\npkgrel=1\n_build=1\n');
    git(work, ['push', '-q', 'origin', `${botOid}:refs/heads/auto/sync-rebuilds-demo`]);
    const fortyMinAgo = new Date(Date.now() - 40 * 60 * 1000).toISOString();
    const fiveMinAgo = new Date(Date.now() - 5 * 60 * 1000).toISOString();
    const simRun = (branch, committedDate, rollup) => run(branch, {
      STUB_PR: '42',
      STUB_VIEW: JSON.stringify({
        mergeable: 'MERGEABLE',
        commits: [{ oid: botOid, authors: [{ login: 'omarchy-pkgs-sync' }], committedDate }],
        statusCheckRollup: rollup,
      }),
    });
    const simOnlyRollup = [
      { name: 'build (demo, aarch64, edge, aarch64)', status: 'COMPLETED', conclusion: 'SUCCESS', workflowName: 'Build changed packages' },
      { name: 'simulate', status: 'COMPLETED', conclusion: 'FAILURE', workflowName: 'Build changed packages' },
      { name: 'result', status: 'COMPLETED', conclusion: 'FAILURE', workflowName: 'Build changed packages' },
    ];
    assert.deepEqual(simRun('auto/sync-rebuilds-demo', fortyMinAgo, simOnlyRollup),
      { push: 'true', pr: '42', reason: 'simulate-retry' });
    assert.deepEqual(simRun('auto/sync-rebuilds-demo', fiveMinAgo, simOnlyRollup),
      { push: 'false', pr: '42', reason: 'unchanged' });
    assert.deepEqual(simRun('auto/sync-upstream-demo', fortyMinAgo, simOnlyRollup),
      { push: 'false', pr: '42', reason: 'unchanged' });
    assert.deepEqual(simRun('auto/sync-rebuilds-demo', fortyMinAgo, [
      { name: 'build (demo, aarch64, edge, aarch64)', status: 'COMPLETED', conclusion: 'FAILURE', workflowName: 'Build changed packages' },
      { name: 'simulate', status: 'COMPLETED', conclusion: 'FAILURE', workflowName: 'Build changed packages' },
      { name: 'result', status: 'COMPLETED', conclusion: 'FAILURE', workflowName: 'Build changed packages' },
    ]), { push: 'false', pr: '42', reason: 'unchanged' });
    assert.deepEqual(simRun('auto/sync-rebuilds-demo', fortyMinAgo, [
      ...simOnlyRollup,
      { name: 'self-tests', status: 'IN_PROGRESS', conclusion: '', workflowName: 'Tests' },
    ]), { push: 'false', pr: '42', reason: 'unchanged' });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test('package-prs.yml and callers grant checks/statuses read permissions for should-push-pr.sh', () => {
  const pprs = readFileSync(join(__dirname, '../.github/workflows/package-prs.yml'), 'utf8');
  assert.match(pprs, /name: Check whether the PR needs an update[\s\S]*?GH_TOKEN: \$\{\{ github\.token \}\}/);
  for (const file of ['package-prs.yml', 'sync-upstream.yml', 'sync-rebuilds.yml']) {
    const wf = readFileSync(join(__dirname, '../.github/workflows', file), 'utf8');
    assert.match(wf, /checks: read/);
    assert.match(wf, /statuses: read/);
    assert.match(wf, /pull-requests: read/);
  }
});

test('approve-pr.yml resets build-approved on synchronize and reopened with isolated job permissions', () => {
  const text = readFileSync(join(__dirname, '../.github/workflows/approve-pr.yml'), 'utf8');
  assert.match(text, /pull_request_target:\n    types: \[opened, synchronize, reopened, labeled\]/);
  assert.doesNotMatch(text, /mitchellh|setup-nu|head\.sha \}\}|head\.ref \}\}|refs\/pull\//);

  const jobs = parseWorkflowJobs(text);
  const reset = jobs.get('reset');
  const approveJob = jobs.get('approve');
  assert.ok(reset && approveJob);

  assert.match(reset.body, /permissions:\n      contents: read\n      issues: read\n      pull-requests: write\n/);
  assert.doesNotMatch(reset.body, /actions: write/);
  assert.match(reset.body, /cancel-in-progress: false/);
  assert.match(reset.body, /synchronize.*reopened|reopened.*synchronize/s);
  assert.match(reset.body, /resetBuildApproval\(/);

  assert.match(approveJob.body, /permissions:\n      contents: read\n      pull-requests: read\n      actions: write\n/);
  assert.doesNotMatch(approveJob.body, /pull-requests: write/);
  assert.match(approveJob.body, /contains\(github\.event\.pull_request\.labels\.\*\.name, 'build-approved'\) &&/);
  assert.match(approveJob.body, /github\.event\.action != 'labeled' \|\| github\.event\.label\.name == 'build-approved'/);
  assert.match(approveJob.body, /cancel-in-progress: true/);
  assert.match(approveJob.body, /group: approve-pr-\$\{\{ github\.event\.pull_request\.number \}\}\n/);
});

test('resetBuildApproval clears stale build-approved and preserves trusted authors or fresh approvals', async () => {
  const { resetBuildApproval } = require('../.github/scripts/approve-pr-workflows.cjs');
  const runReset = async ({
    vouchStatus = 'unknown', action = 'synchronize', updatedAt = '2026-11-28T10:00:00Z',
    eventPages = [[]], failEvents = false, removeStatus,
  } = {}) => {
    const removed = [];
    const repo = { owner: 'omacom', repo: 'omarchy-pkgs' };
    const github = {
      rest: {
        issues: {
          listEvents: async () => { throw new Error('expected github.paginate'); },
          removeLabel: async args => {
            removed.push(args);
            if (removeStatus) throw Object.assign(new Error(String(removeStatus)), { status: removeStatus });
          },
        },
      },
      paginate: async (method, args) => {
        assert.equal(method, github.rest.issues.listEvents);
        assert.deepEqual(args, { ...repo, issue_number: 77, per_page: 100 });
        if (failEvents) throw Object.assign(new Error('503'), { status: 503 });
        return eventPages.flat();
      },
    };
    const context = {
      repo: { owner: 'omacom', repo: 'omarchy-pkgs' },
      payload: { action, pull_request: { number: 77, updated_at: updatedAt, user: { login: 'stranger' } } },
    };
    await resetBuildApproval({ github, context, core: { info() {} }, vouchStatus });
    return removed;
  };

  const cleared = [{ owner: 'omacom', repo: 'omarchy-pkgs', issue_number: 77, name: 'build-approved' }];
  const freshLabel = { event: 'labeled', label: { name: 'build-approved' }, created_at: '2026-11-28T10:00:05Z' };
  const freshOtherLabel = { event: 'labeled', label: { name: 'needs-review' }, created_at: '2026-11-28T10:00:05Z' };
  const freshUnlabeled = { event: 'unlabeled', label: { name: 'build-approved' }, created_at: '2026-11-28T10:00:05Z' };
  const sameSecondReopened = { event: 'reopened', created_at: '2026-11-28T10:00:00Z' };
  const sameSecondLabel = { event: 'labeled', label: { name: 'build-approved' }, created_at: '2026-11-28T10:00:00Z' };
  const page1 = Array.from({ length: 100 }, () => ({ event: 'labeled', label: { name: 'other' }, created_at: '2026-11-28T09:59:00Z' }));

  for (const [label, opts] of [
    ['unknown on synchronize', { vouchStatus: 'unknown', action: 'synchronize' }],
    ['unknown on reopened', { vouchStatus: 'unknown', action: 'reopened' }],
    ['fresh unrelated label still clears', { eventPages: [[freshOtherLabel]] }],
    ['fresh unlabeled event still clears', { eventPages: [[freshUnlabeled]] }],
    ['missing updated_at fails closed', { updatedAt: '', eventPages: [[freshLabel]] }],
    ['same-second label on synchronize fails closed', { eventPages: [[sameSecondLabel]] }],
    ['same-second reopened does not relax synchronize', { action: 'synchronize', eventPages: [[sameSecondReopened, sameSecondLabel]] }],
    ['same-second label before reopened fails closed', { action: 'reopened', eventPages: [[sameSecondLabel, sameSecondReopened]] }],
    ['second same-second reopened invalidates earlier label', { action: 'reopened', eventPages: [[sameSecondReopened, sameSecondLabel, sameSecondReopened]] }],
    ['listEvents error fails closed', { failEvents: true }],
    ['denounced even with fresh label', { vouchStatus: 'denounced', eventPages: [[freshLabel]] }],
    ['lookup error even with fresh label', { vouchStatus: 'error', eventPages: [[freshLabel]] }],
    ['already removed (404)', { vouchStatus: 'unknown', removeStatus: 404 }],
  ]) {
    assert.deepEqual(await runReset(opts), cleared, label);
  }

  assert.deepEqual(await runReset({ eventPages: [page1, [freshLabel]] }), [], 'preserves build-approved reapplied after event (including past page 1)');
  assert.deepEqual(await runReset({ action: 'reopened', eventPages: [[sameSecondReopened, sameSecondLabel]] }), [], 'preserves build-approved applied right after reopened in the same second');
  assert.deepEqual(await runReset({ action: 'reopened', eventPages: [[sameSecondReopened, sameSecondLabel, sameSecondReopened, sameSecondLabel]] }), [], 'preserves build-approved applied after a second same-second reopen');
  await assert.rejects(runReset({ removeStatus: 500 }), /500/, 'reports a label removal error');

  for (const vouchStatus of ['collaborator', 'vouched', 'bot']) {
    assert.deepEqual(await runReset({ vouchStatus, failEvents: true }), [], vouchStatus);
  }
});
