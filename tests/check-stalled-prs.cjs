const assert = require('node:assert/strict');
const { test } = require('node:test');
const { mkdtempSync, readFileSync, writeFileSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const checkStalledPrs = require('../.github/scripts/check-stalled-prs.cjs');

const NOW = new Date('2026-12-26T08:00:00Z');

function makePr({ checkCompletedAt, state = 'SUCCESS', ...overrides } = {}) {
  const updatedAt = overrides.updatedAt ?? '2026-12-20T08:00:00Z';
  const rollup = state === null ? null : {
    state,
    contexts: {
      nodes: checkCompletedAt === undefined
        ? [{ completedAt: updatedAt }]
        : (checkCompletedAt === null ? [] : [{ completedAt: checkCompletedAt }]),
    },
  };
  return {
    number: 100,
    title: 'Sync upstream (six-hourly): foo 1.0.0-1',
    url: 'https://github.com/omacom/omarchy-pkgs/pull/100',
    createdAt: '2026-12-20T08:00:00Z',
    updatedAt,
    isDraft: false,
    autoMergeRequest: null,
    commits: { nodes: [{ commit: { statusCheckRollup: rollup } }] },
    ...overrides,
  };
}

function fixture(t, {
  pages = [[]],
  pinnedVersion = '2.339.1',
  cloudInitContent,
  releases = [{
    tag_name: 'v2.339.1',
    published_at: '2026-12-16T14:41:58Z',
    html_url: 'https://github.com/actions/runner/releases/tag/v2.339.1',
    draft: false,
    prerelease: false,
  }],
  graphqlError = null,
  releaseError = null,
} = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'stalled-prs-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const cloudInitPath = join(dir, 'runner-cloud-init.yaml');
  writeFileSync(
    cloudInitPath,
    cloudInitContent ?? `      RUNNER_VERSION=${pinnedVersion}\n      RUNNER_SHA256=deadbeef\n`,
  );

  const cursors = [];
  const outputs = {};
  let summary = '';
  let summaryWritten = false;

  const github = {
    graphql: async (_query, variables) => {
      assert.equal(variables.owner, 'omacom');
      assert.equal(variables.repo, 'omarchy-pkgs');
      cursors.push(variables.cursor);
      if (graphqlError) throw graphqlError;
      const index = cursors.length - 1;
      const page = pages[index];
      if (!page) throw new Error(`Unexpected page ${index}`);
      if (Array.isArray(page)) {
        const hasNextPage = index + 1 < pages.length;
        return {
          repository: {
            pullRequests: {
              pageInfo: { hasNextPage, endCursor: hasNextPage ? `cursor-${index + 1}` : null },
              nodes: page,
            },
          },
        };
      }
      return { repository: { pullRequests: page } };
    },
    rest: {
      repos: {
        listReleases: async ({ owner, repo, page }) => {
          assert.equal(owner, 'actions');
          assert.equal(repo, 'runner');
          if (releaseError) throw releaseError;
          return { data: page === 1 ? releases : [] };
        },
      },
    },
  };

  const invoke = (overrides = {}) => checkStalledPrs({
    github,
    context: {
      serverUrl: 'https://github.com',
      repo: { owner: 'omacom', repo: 'omarchy-pkgs' },
      runId: 4242,
    },
    core: {
      setOutput: (name, value) => { outputs[name] = value; },
      summary: {
        addRaw: html => {
          summary = html;
          return { write: async () => { summaryWritten = true; } };
        },
      },
    },
    now: NOW,
    cloudInitPath,
    ...overrides,
  });

  return {
    cursors,
    outputs,
    invoke,
    get summary() { return summary; },
    get summaryWritten() { return summaryWritten; },
  };
}

test('healthy state outputs empty content and still writes step summary', async t => {
  const f = fixture(t, {
    pages: [[
      makePr({ number: 1, autoMergeRequest: { enabledAt: '2026-12-20T08:00:00Z' } }),
      makePr({ number: 2, updatedAt: '2026-12-25T09:00:00Z' }),
      makePr({ number: 3, state: 'PENDING' }),
      makePr({ number: 4, state: 'EXPECTED' }),
      makePr({ number: 5, state: null }),
    ]],
  });

  const result = await f.invoke();
  assert.equal(result.content, '');
  assert.equal(f.outputs.content, '');
  assert.deepEqual(result.failingPrs, []);
  assert.deepEqual(result.greenUnarmedPrs, []);
  assert.equal(result.runner.stale, false);
  assert.equal(f.summaryWritten, true);
  assert.match(f.summary, /No stalled automated PRs/);
  assert.match(f.summary, /2\.339\.1/);
});

test('flags failing and error automated PRs with age and link', async t => {
  const f = fixture(t, {
    pages: [[
      makePr({
        number: 5856,
        title: 'Sync upstream (six-hourly): flea 1.2.3-1',
        url: 'https://github.com/omacom/omarchy-pkgs/pull/5856',
        createdAt: '2026-12-16T20:00:00Z',
        updatedAt: '2026-12-16T20:00:00Z',
        autoMergeRequest: { enabledAt: '2026-12-16T20:01:00Z' },
        state: 'FAILURE',
      }),
      makePr({
        number: 3939,
        title: 'Sync upstream (six-hourly): sunshine 2026.11-1',
        url: 'https://github.com/omacom/omarchy-pkgs/pull/3939',
        createdAt: '2026-11-29T08:00:00Z',
        updatedAt: '2026-12-25T08:00:00Z',
        state: 'ERROR',
      }),
    ]],
  });

  const result = await f.invoke();
  assert.equal(result.failingPrs.length, 2);
  assert.equal(result.greenUnarmedPrs.length, 0);
  assert.match(f.outputs.content, /Failing automated PRs \(2\)/);
  assert.match(f.outputs.content, /href="https:\/\/github\.com\/omacom\/omarchy-pkgs\/pull\/5856">#5856 Sync upstream \(six-hourly\): flea 1\.2\.3-1<\/a> \(failure, 9d\)/);
  assert.match(f.outputs.content, /href="https:\/\/github\.com\/omacom\/omarchy-pkgs\/pull\/3939">#3939 Sync upstream \(six-hourly\): sunshine 2026\.11-1<\/a> \(error, 27d\)/);
  assert.match(f.outputs.content, /actions\/runs\/4242">View run<\/a>/);
  assert.equal(f.summary, f.outputs.content);
});

test('flags green unarmed PRs based on check completion time rather than PR comments', async t => {
  const f = fixture(t, {
    pages: [[
      makePr({
        number: 201,
        title: 'Ready unarmed exact 24h',
        url: 'https://github.com/omacom/omarchy-pkgs/pull/201',
        updatedAt: '2026-12-26T07:00:00Z',
        checkCompletedAt: '2026-12-25T08:00:00Z',
      }),
      makePr({
        number: 202,
        title: 'Draft awaiting review',
        url: 'https://github.com/omacom/omarchy-pkgs/pull/202',
        updatedAt: '2026-12-26T07:30:00Z',
        checkCompletedAt: '2026-12-23T08:00:00Z',
        isDraft: true,
      }),
      makePr({
        number: 203,
        title: 'Old PR that just turned green 2h ago',
        url: 'https://github.com/omacom/omarchy-pkgs/pull/203',
        createdAt: '2026-12-10T08:00:00Z',
        updatedAt: '2026-12-20T08:00:00Z',
        checkCompletedAt: '2026-12-26T06:00:00Z',
      }),
      makePr({
        number: 204,
        title: 'Green armed',
        url: 'https://github.com/omacom/omarchy-pkgs/pull/204',
        updatedAt: '2026-12-20T08:00:00Z',
        autoMergeRequest: { enabledAt: '2026-12-20T08:01:00Z' },
      }),
    ]],
  });

  const result = await f.invoke();
  assert.deepEqual(result.greenUnarmedPrs.map(pr => pr.number), [201, 202]);
  assert.match(f.outputs.content, /Green automated PRs awaiting merge \(2\)/);
  assert.match(f.outputs.content, /#201 Ready unarmed exact 24h<\/a> \(unarmed, 1d\)/);
  assert.match(f.outputs.content, /#202 Draft awaiting review<\/a> \(unarmed, draft, 3d\)/);
  assert.doesNotMatch(f.outputs.content, /#203/);
  assert.doesNotMatch(f.outputs.content, /#204/);
});

test('paginates across multiple GraphQL pages using endCursor', async t => {
  const f = fixture(t, {
    pages: [
      [makePr({ number: 1, autoMergeRequest: { enabledAt: '2026-12-20T08:00:00Z' } })],
      [makePr({
        number: 102,
        title: 'Page two failure',
        url: 'https://github.com/omacom/omarchy-pkgs/pull/102',
        createdAt: '2026-12-24T08:00:00Z',
        state: 'FAILURE',
      })],
    ],
  });

  const result = await f.invoke();
  assert.deepEqual(f.cursors, [null, 'cursor-1']);
  assert.deepEqual(result.failingPrs.map(pr => pr.number), [102]);
  assert.match(f.outputs.content, /#102 Page two failure/);
});

test('fails closed if GraphQL reports hasNextPage without endCursor', async t => {
  const f = fixture(t, {
    pages: [{ pageInfo: { hasNextPage: true, endCursor: null }, nodes: [] }],
  });

  await assert.rejects(() => f.invoke(), /endCursor/);
});

test('flags stale RUNNER_VERSION when latest release is at least 14 days old', async t => {
  const f = fixture(t, {
    pinnedVersion: '2.339.2',
    releases: [
      {
        tag_name: 'v2.339.10',
        published_at: '2026-12-12T08:00:00Z',
        html_url: 'https://github.com/actions/runner/releases/tag/v2.339.10',
        draft: false,
        prerelease: false,
      },
      {
        tag_name: 'v2.339.2',
        published_at: '2026-11-20T08:00:00Z',
        html_url: 'https://github.com/actions/runner/releases/tag/v2.339.2',
        draft: false,
        prerelease: false,
      },
    ],
  });

  const result = await f.invoke();
  assert.equal(result.runner.stale, true);
  assert.equal(result.runner.pinned, '2.339.2');
  assert.equal(result.runner.latest, '2.339.10');
  assert.equal(result.runner.releaseDate, '2026-12-12');
  assert.match(f.outputs.content, /Stale runner pin/);
  assert.match(f.outputs.content, /2\.339\.2/);
  assert.match(f.outputs.content, /href="https:\/\/github\.com\/actions\/runner\/releases\/tag\/v2\.339\.10">v2\.339\.10<\/a>/);
  assert.match(f.outputs.content, /released 2026-12-12, 14d ago/);
});

test('does not reset runner staleness age when a fresh patch release ships later', async t => {
  const f = fixture(t, {
    pinnedVersion: '2.339.1',
    releases: [
      {
        tag_name: 'v2.340.1',
        published_at: '2026-12-26T00:00:00Z',
        html_url: 'https://github.com/actions/runner/releases/tag/v2.340.1',
        draft: false,
        prerelease: false,
      },
      {
        tag_name: 'v2.340.0-pre',
        published_at: '2026-11-01T00:00:00Z',
        html_url: 'https://github.com/actions/runner/releases/tag/v2.340.0-pre',
        draft: false,
        prerelease: true,
      },
      {
        tag_name: 'v2.340.0',
        published_at: '2026-11-27T08:00:00Z',
        html_url: 'https://github.com/actions/runner/releases/tag/v2.340.0',
        draft: false,
        prerelease: false,
      },
      {
        tag_name: 'v2.339.1',
        published_at: '2026-11-01T08:00:00Z',
        html_url: 'https://github.com/actions/runner/releases/tag/v2.339.1',
        draft: false,
        prerelease: false,
      },
    ],
  });

  const result = await f.invoke();
  assert.equal(result.runner.stale, true);
  assert.equal(result.runner.latest, '2.340.1');
  assert.equal(result.runner.firstNewer, '2.340.0');
  assert.equal(result.runner.releaseDate, '2026-11-27');
  assert.match(f.outputs.content, /behind <a href="https:\/\/github\.com\/actions\/runner\/releases\/tag\/v2\.340\.1">v2\.340\.1<\/a> \(first newer release v2\.340\.0 on 2026-11-27, 29d ago\)/);
});

test('stays quiet when newer actions/runner release is under 14 days old', async t => {
  const f = fixture(t, {
    pinnedVersion: '2.339.1',
    releases: [
      {
        tag_name: 'v2.340.0',
        published_at: '2026-12-13T08:00:00Z',
        html_url: 'https://github.com/actions/runner/releases/tag/v2.340.0',
        draft: false,
        prerelease: false,
      },
      {
        tag_name: 'v2.339.1',
        published_at: '2026-11-01T08:00:00Z',
        html_url: 'https://github.com/actions/runner/releases/tag/v2.339.1',
        draft: false,
        prerelease: false,
      },
    ],
  });

  const result = await f.invoke();
  assert.equal(result.runner.stale, false);
  assert.equal(f.outputs.content, '');
});

test('stays quiet when pinned RUNNER_VERSION matches or exceeds latest', async t => {
  const f = fixture(t, {
    pinnedVersion: '2.340.0',
    releases: [{
      tag_name: 'v2.339.1',
      published_at: '2026-11-01T08:00:00Z',
      html_url: 'https://github.com/actions/runner/releases/tag/v2.339.1',
      draft: false,
      prerelease: false,
    }],
  });

  const result = await f.invoke();
  assert.equal(result.runner.stale, false);
  assert.equal(f.outputs.content, '');
});

test('fails closed on GraphQL error, runner API error, or malformed RUNNER_VERSION', async t => {
  const gqlFail = fixture(t, { graphqlError: new Error('GraphQL 502') });
  await assert.rejects(() => gqlFail.invoke(), /GraphQL 502/);
  assert.equal(gqlFail.outputs.content, undefined);

  const relFail = fixture(t, { releaseError: new Error('Runner API rate limited') });
  await assert.rejects(() => relFail.invoke(), /Runner API rate limited/);
  assert.equal(relFail.outputs.content, undefined);

  const badPin = fixture(t, { cloudInitContent: 'RUNNER_VERSION=not-a-semver\n' });
  await assert.rejects(() => badPin.invoke(), /Invalid RUNNER_VERSION/);
});

test('escapes HTML metacharacters in PR titles and URLs', async t => {
  const f = fixture(t, {
    pages: [[
      makePr({
        number: 777,
        title: '<script>alert("x&y")</script>',
        url: 'https://github.com/omacom/omarchy-pkgs/pull/777?a=1&b="2"',
        createdAt: '2026-12-20T08:00:00Z',
        state: 'FAILURE',
      }),
    ]],
  });

  await f.invoke();
  assert.doesNotMatch(f.outputs.content, /<script>/);
  assert.match(f.outputs.content, /&lt;script&gt;alert\(&quot;x&amp;y&quot;\)&lt;\/script&gt;/);
  assert.match(f.outputs.content, /href="https:\/\/github\.com\/omacom\/omarchy-pkgs\/pull\/777\?a=1&amp;b=&quot;2&quot;"/);
});

test('reads real ci/runner-cloud-init.yaml cleanly', async t => {
  const f = fixture(t, {
    releases: [{
      tag_name: 'v2.0.0',
      published_at: '2020-01-01T00:00:00Z',
      html_url: 'https://github.com/actions/runner/releases/tag/v2.0.0',
      draft: false,
      prerelease: false,
    }],
  });
  const realCloudInit = join(__dirname, '../ci/runner-cloud-init.yaml');
  const result = await f.invoke({ cloudInitPath: realCloudInit });
  assert.match(result.runner.pinned, /^\d+\.\d+\.\d+$/);
  assert.equal(result.runner.stale, false);
});

test('workflow gates Basecamp alerts on non-empty content and scheduled runs', () => {
  const workflow = readFileSync(join(__dirname, '../.github/workflows/check-stalled-prs.yml'), 'utf8');
  assert.match(workflow, /steps\.check\.outputs\.content != ''/);
  assert.match(workflow, /github\.event_name == 'schedule' \|\| inputs\.scheduled == true/);
  assert.match(workflow, /persist-credentials:\s*false/);
});
