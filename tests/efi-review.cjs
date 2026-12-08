const assert = require('node:assert/strict');
const { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync } = require('node:fs');
const { join } = require('node:path');
const { tmpdir } = require('node:os');
const { execFileSync } = require('node:child_process');
const { test } = require('node:test');

const ROOT = join(__dirname, '..');
const efiReview = require('../.github/scripts/efi-review.cjs');
const { decide, combineDecisions, loadPolicy, resolveTargetShas, STATUS_CONTEXT } = efiReview;
const autoMerge = require('../.github/scripts/auto-merge-pr.cjs');

const HEAD = 'a'.repeat(40);
const OLD = 'b'.repeat(40);

const samplePolicy = {
  packages: [
    'linux-omarchy',
    'linux-omarchy-efi-signed',
    'systemd-boot-omarchy-signed',
  ],
  reviewers: [
    { id: 3412241, login: 'emirb' },
    { id: 1630358, login: 'ryanrhughes' },
    { id: 2741, login: 'dhh' },
    { id: 250723, login: 'kwilczynski' },
    { id: 74932975, login: 'birkskyum' },
  ],
};

function makePR(overrides = {}) {
  return {
    number: 5116,
    state: 'open',
    changed_files: 1,
    user: { id: 250723, login: 'kwilczynski' },
    base: { ref: 'master', sha: 'c'.repeat(40), repo: { default_branch: 'master' } },
    head: { sha: HEAD },
    ...overrides,
  };
}

const efiFiles = [{ filename: 'pkgbuilds/linux-omarchy/PKGBUILD' }];
const normalFiles = [{ filename: 'pkgbuilds/zed/PKGBUILD' }];

test('non-EFI PR passes immediately with no reviews', () => {
  const res = decide({ pr: makePR(), files: normalFiles, reviews: [], policy: samplePolicy });
  assert.equal(res.state, 'success');
  assert.match(res.description, /No EFI-signed recipes changed/);
});

test('EFI PR with no reviews fails and names eligible non-author maintainers', () => {
  const res = decide({ pr: makePR(), files: efiFiles, reviews: [], policy: samplePolicy });
  assert.equal(res.state, 'failure');
  assert.match(res.description, /Needs approving review on aaaaaaa/);
  assert.match(res.description, /@emirb/);
  assert.doesNotMatch(res.description, /@kwilczynski/);
  assert.ok(res.description.length <= 140);
});

test('EFI PR approves on exact head SHA from a non-author maintainer by numeric ID', () => {
  const res = decide({
    pr: makePR(),
    files: efiFiles,
    reviews: [
      { user: { id: 3412241, login: 'renamed-login' }, state: 'APPROVED', commit_id: HEAD },
      { user: { id: 3412241, login: 'renamed-login' }, state: 'COMMENTED', commit_id: HEAD },
    ],
    policy: samplePolicy,
  });
  assert.equal(res.state, 'success');
  assert.match(res.description, /Approved on aaaaaaa by @emirb/);
});

test('EFI PR rejects self-approval, non-maintainer approval, stale SHA, and dismissed approval', () => {
  const selfApprove = decide({
    pr: makePR(),
    files: efiFiles,
    reviews: [{ user: { id: 250723, login: 'kwilczynski' }, state: 'APPROVED', commit_id: HEAD }],
    policy: samplePolicy,
  });
  assert.equal(selfApprove.state, 'failure');

  const outsider = decide({
    pr: makePR(),
    files: efiFiles,
    reviews: [{ user: { id: 9999999, login: 'emirb' }, state: 'APPROVED', commit_id: HEAD }],
    policy: samplePolicy,
  });
  assert.equal(outsider.state, 'failure');

  const stale = decide({
    pr: makePR(),
    files: efiFiles,
    reviews: [{ user: { id: 3412241, login: 'emirb' }, state: 'APPROVED', commit_id: OLD }],
    policy: samplePolicy,
  });
  assert.equal(stale.state, 'failure');
  assert.match(stale.description, /stale/i);
  assert.ok(stale.description.length <= 140);

  const dismissed = decide({
    pr: makePR(),
    files: efiFiles,
    reviews: [{ user: { id: 3412241, login: 'emirb' }, state: 'DISMISSED', commit_id: HEAD }],
    policy: samplePolicy,
  });
  assert.equal(dismissed.state, 'failure');
});

test('EFI PR fails when any EFI maintainer holds an unresolved CHANGES_REQUESTED', () => {
  const blocked = decide({
    pr: makePR(),
    files: efiFiles,
    reviews: [
      { user: { id: 3412241, login: 'emirb' }, state: 'APPROVED', commit_id: HEAD },
      { user: { id: 1630358, login: 'ryanrhughes' }, state: 'CHANGES_REQUESTED', commit_id: HEAD },
      { user: { id: 1630358, login: 'ryanrhughes' }, state: 'COMMENTED', commit_id: HEAD },
    ],
    policy: samplePolicy,
  });
  assert.equal(blocked.state, 'failure');
  assert.match(blocked.description, /Changes requested by @ryanrhughes/);

  const cleared = decide({
    pr: makePR(),
    files: efiFiles,
    reviews: [
      { user: { id: 1630358, login: 'ryanrhughes' }, state: 'CHANGES_REQUESTED', commit_id: OLD },
      { user: { id: 1630358, login: 'ryanrhughes' }, state: 'APPROVED', commit_id: HEAD },
    ],
    policy: samplePolicy,
  });
  assert.equal(cleared.state, 'success');
});

test('rename out of an EFI package directory and truncated file diffs require EFI approval', () => {
  const renamed = decide({
    pr: makePR(),
    files: [{ filename: 'pkgbuilds/other/PKGBUILD', previous_filename: 'pkgbuilds/systemd-boot-omarchy-signed/PKGBUILD' }],
    reviews: [],
    policy: samplePolicy,
  });
  assert.equal(renamed.state, 'failure');

  const truncated = decide({
    pr: makePR({ changed_files: 350 }),
    files: normalFiles,
    reviews: [],
    policy: samplePolicy,
  });
  assert.equal(truncated.state, 'failure');

  const atLimit = decide({
    pr: makePR({ changed_files: 300 }),
    files: Array.from({ length: 300 }, (_, i) => ({ filename: `pkgbuilds/p${i}/PKGBUILD` })),
    reviews: [],
    policy: samplePolicy,
  });
  assert.equal(atLimit.state, 'failure');

  const truncatedApproved = decide({
    pr: makePR({ changed_files: 350 }),
    files: normalFiles,
    reviews: [{ user: { id: 3412241, login: 'emirb' }, state: 'APPROVED', commit_id: HEAD }],
    policy: samplePolicy,
  });
  assert.equal(truncatedApproved.state, 'success');
});

test('closed or merged PRs are skipped so post-merge reviews do not overwrite statuses', () => {
  const res = decide({ pr: makePR({ state: 'closed' }), files: efiFiles, reviews: [], policy: samplePolicy });
  assert.equal(res.skip, true);
});

test('shared head SHA fails if any open PR on that SHA is unapproved or has CHANGES_REQUESTED', async () => {
  const combined = combineDecisions([
    { number: 101, decision: { state: 'success', description: 'Approved on aaaaaaa by @emirb' } },
    { number: 102, decision: { state: 'failure', description: 'Needs approving review on aaaaaaa from @emirb' } },
  ]);
  assert.equal(combined.state, 'failure');
  assert.match(combined.description, /^#102: Needs approving review/);

  const posted = [];
  const reviewsByPR = {
    101: [{ user: { id: 3412241, login: 'emirb' }, state: 'APPROVED', commit_id: HEAD }],
    102: [],
  };
  const github = {
    rest: {
      pulls: {
        get: async ({ pull_number }) => ({ data: makePR({ number: pull_number }) }),
        list: 'PULLS_LIST',
        listReviews: 'LIST_REVIEWS',
      },
      repos: {
        compareCommitsWithBasehead: async () => ({ data: { files: efiFiles } }),
        createCommitStatus: async params => { posted.push(params); },
      },
    },
    paginate: async (fn, params) => {
      if (fn === 'PULLS_LIST') return [{ number: 101, head: { sha: HEAD } }, { number: 102, head: { sha: HEAD } }, { number: 103, head: { sha: OLD } }];
      return reviewsByPR[params.pull_number];
    },
  };
  await efiReview({
    github,
    context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' }, serverUrl: 'https://github.com', runId: 42 },
    core: { info: () => {} },
    sha: HEAD,
    policy: samplePolicy,
  });
  assert.equal(posted.length, 1);
  assert.equal(posted[0].sha, HEAD);
  assert.equal(posted[0].context, STATUS_CONTEXT);
  assert.equal(posted[0].state, 'failure');
  assert.match(posted[0].description, /^#102:/);

  // Once both PRs sharing HEAD are approved, the commit status turns green.
  reviewsByPR[102] = [{ user: { id: 1630358, login: 'ryanrhughes' }, state: 'APPROVED', commit_id: HEAD }];
  await efiReview({
    github,
    context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' }, serverUrl: 'https://github.com', runId: 43 },
    core: { info: () => {} },
    sha: HEAD,
    policy: samplePolicy,
  });
  assert.equal(posted.length, 2);
  assert.equal(posted[1].state, 'success');
  assert.equal(posted[1].target_url, 'https://github.com/omacom/omarchy-pkgs/actions/runs/43');

  // resolveTargetShas resolves PR events (including closed and old synchronize SHA) and workflow_run.
  const fromPR = await resolveTargetShas({ github, context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' }, payload: { action: 'opened' } }, number: '101' });
  assert.deepEqual(fromPR, [HEAD]);
  const fromSync = await resolveTargetShas({ github, context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' }, payload: { action: 'synchronize', before: OLD } }, number: '101' });
  assert.deepEqual(fromSync, [HEAD, OLD]);
  const closedGH = { rest: { pulls: { get: async () => ({ data: makePR({ number: 102, state: 'closed' }) }) } } };
  const fromClosed = await resolveTargetShas({ github: closedGH, context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' }, payload: { action: 'closed' } }, number: '102' });
  assert.deepEqual(fromClosed, [HEAD]);
  const fromClosedDispatch = await resolveTargetShas({ github: closedGH, context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' }, payload: {} }, number: '102' });
  assert.deepEqual(fromClosedDispatch, []);
  const fromRun = await resolveTargetShas({ github, context: { repo: { owner: 'omacom', repo: 'omarchy-pkgs' }, payload: { workflow_run: { head_sha: HEAD } } }, number: '' });
  assert.deepEqual(fromRun, [HEAD]);
});

test('auto-merge-pr.cjs imports cleanly in a .github-only sparse checkout without release/efi-policy.json', () => {
  const dir = mkdtempSync(join(tmpdir(), 'sparse-gh-'));
  try {
    mkdirSync(join(dir, '.github/scripts'), { recursive: true });
    cpSync(join(ROOT, '.github/scripts/auto-merge-pr.cjs'), join(dir, '.github/scripts/auto-merge-pr.cjs'));
    cpSync(join(ROOT, '.github/scripts/efi-review.cjs'), join(dir, '.github/scripts/efi-review.cjs'));
    const out = execFileSync(process.execPath, [
      '-e',
      'const m = require("./.github/scripts/auto-merge-pr.cjs"); console.log(typeof m.authorStatus);',
    ], { cwd: dir, encoding: 'utf8' }).trim();
    assert.equal(out, 'function');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('release/efi-policy.json matches bin/efi-sign-pkg, auto-merge-pr.cjs, and .github/CODEOWNERS', () => {
  const policy = loadPolicy(join(ROOT, 'release/efi-policy.json'));
  assert.ok(policy.packages.length > 0);
  assert.ok(policy.reviewers.length > 0);

  const signPkg = readFileSync(join(ROOT, 'bin/efi-sign-pkg'), 'utf8');
  const block = signPkg.match(/EFI_SIGN_TARGETS[\s\S]*?=\s*\{([\s\S]*?)\n\}/);
  assert.ok(block, 'EFI_SIGN_TARGETS block not found in bin/efi-sign-pkg');
  const signTargets = [...new Set([...block[1].matchAll(/\("([^"]+)",\s*"[^"]+"\):/g)].map(m => m[1]))].sort();
  assert.deepEqual([...policy.packages].sort(), signTargets);

  for (const pkg of policy.packages) {
    const decision = autoMerge.decide({
      pr: {
        state: 'open',
        draft: false,
        changed_files: 1,
        user: { login: 'kwilczynski' },
        base: { ref: 'master', repo: { default_branch: 'master' } },
        head: { ref: 'fix', repo: { full_name: 'omacom/omarchy-pkgs' } },
      },
      files: [{ filename: `pkgbuilds/${pkg}/PKGBUILD`, status: 'modified' }],
      vouchStatus: 'collaborator',
      repository: 'omacom/omarchy-pkgs',
    });
    assert.equal(decision.enable, false, `${pkg} must never auto-merge`);
  }

  const codeowners = readFileSync(join(ROOT, '.github/CODEOWNERS'), 'utf8')
    .split('\n')
    .map(l => l.trim())
    .filter(l => l && !l.startsWith('#'));
  const wantOwners = policy.reviewers.map(r => `@${r.login}`).join(' ');
  for (const pkg of policy.packages) {
    assert.ok(
      codeowners.includes(`/pkgbuilds/${pkg}/ ${wantOwners}`),
      `.github/CODEOWNERS missing exact entry for /pkgbuilds/${pkg}/`
    );
  }
  for (const file of [
    '/release/efi-policy.json',
    '/.github/CODEOWNERS',
    '/.github/workflows/efi-review.yml',
    '/.github/workflows/efi-review-trigger.yml',
    '/.github/scripts/efi-review.cjs',
  ]) {
    assert.ok(codeowners.includes(`${file} ${wantOwners}`), `.github/CODEOWNERS missing ${file}`);
  }
});

test('efi-review.yml resolves SHA first and locks evaluate on one per-SHA concurrency group', () => {
  const wf = readFileSync(join(ROOT, '.github/workflows/efi-review.yml'), 'utf8');
  assert.match(wf, /\bpull_request_target:\n    types: \[opened, reopened, synchronize, edited, closed\]/);
  assert.match(wf, /\bworkflow_run:\n    workflows: \[EFI review trigger\]\n    types: \[completed\]/);
  assert.match(wf, /ref: \$\{\{ github\.event\.repository\.default_branch \}\}/);
  assert.match(wf, /persist-credentials: false/);
  assert.match(wf, /statuses: write/);
  assert.doesNotMatch(wf, /pull_request_review:|contents: write|pull-requests: write|actions: write|head\.sha \}\}|head\.ref \}\}|refs\/pull\//);
  assert.match(wf, /\n    concurrency:\n      group: efi-review-\$\{\{ matrix\.sha \}\}\n      cancel-in-progress: false/);

  const trig = readFileSync(join(ROOT, '.github/workflows/efi-review-trigger.yml'), 'utf8');
  assert.match(trig, /\bpull_request_review:\n    types: \[submitted, dismissed\]/);
  assert.match(trig, /\npermissions: \{\}\n/);
  assert.doesNotMatch(trig, /actions\/checkout|GITHUB_TOKEN|secrets\./);
});
