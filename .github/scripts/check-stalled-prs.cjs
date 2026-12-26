const { readFileSync } = require('node:fs');

const HOUR_MS = 3_600_000;
const DAY_MS = 86_400_000;

const escape = value => String(value).replace(/[&<>"']/g, char => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
})[char]);
const link = (url, label) => `<a href="${escape(url)}">${escape(label)}</a>`;

const AUTOMATED_PRS_QUERY = `query($owner: String!, $repo: String!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequests(
      states: [OPEN]
      labels: ["automated"]
      first: 100
      after: $cursor
      orderBy: { field: UPDATED_AT, direction: ASC }
    ) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        title
        url
        createdAt
        updatedAt
        isDraft
        autoMergeRequest {
          enabledAt
        }
        commits(last: 1) {
          nodes {
            commit {
              statusCheckRollup {
                state
                contexts(last: 100) {
                  nodes {
                    ... on CheckRun {
                      completedAt
                      startedAt
                    }
                    ... on StatusContext {
                      createdAt
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}`;

function parseAgeMs(timestamp, nowMs, label) {
  const parsed = Date.parse(timestamp);
  if (Number.isNaN(parsed)) {
    throw new Error(`Invalid timestamp for ${label}: ${timestamp}`);
  }
  return Math.max(0, nowMs - parsed);
}

function latestCheckAgeMs(rollup, fallbackTimestamp, nowMs, label) {
  const nodes = rollup?.contexts?.nodes;
  if (Array.isArray(nodes)) {
    let latestMs = -Infinity;
    for (const node of nodes) {
      const ts = node?.completedAt || node?.startedAt || node?.createdAt;
      if (!ts) continue;
      const parsed = Date.parse(ts);
      if (Number.isNaN(parsed)) {
        throw new Error(`Invalid check timestamp for ${label}: ${ts}`);
      }
      if (parsed > latestMs) latestMs = parsed;
    }
    if (latestMs !== -Infinity) return Math.max(0, nowMs - latestMs);
  }
  return parseAgeMs(fallbackTimestamp, nowMs, label);
}

function formatAge(ageMs) {
  const hours = Math.max(0, Math.floor(ageMs / HOUR_MS));
  return hours < 24 ? `${hours}h` : `${Math.floor(hours / 24)}d`;
}

function parseSemver(version) {
  const match = /^v?(\d+)\.(\d+)\.(\d+)$/.exec(String(version).trim());
  if (!match) throw new Error(`Invalid semver version: ${version}`);
  return match.slice(1).map(Number);
}

function compareSemver(a, b) {
  const pa = parseSemver(a);
  const pb = parseSemver(b);
  for (let i = 0; i < 3; i++) {
    if (pa[i] !== pb[i]) return pa[i] - pb[i];
  }
  return 0;
}

function readPinnedRunnerVersion(cloudInitPath) {
  const text = readFileSync(cloudInitPath, 'utf8');
  const matches = [...text.matchAll(/^[ \t]*RUNNER_VERSION=(.*)$/gm)];
  if (matches.length !== 1) {
    throw new Error(`Expected exactly one RUNNER_VERSION in ${cloudInitPath}, found ${matches.length}`);
  }
  const version = matches[0][1].trim();
  if (!/^\d+\.\d+\.\d+$/.test(version)) {
    throw new Error(`Invalid RUNNER_VERSION in ${cloudInitPath}: ${version}`);
  }
  return version;
}

async function listAutomatedPrs(github, repo) {
  const prs = [];
  let cursor = null;
  while (true) {
    const data = await github.graphql(AUTOMATED_PRS_QUERY, { ...repo, cursor });
    const conn = data?.repository?.pullRequests;
    if (!conn || !Array.isArray(conn.nodes) || !conn.pageInfo) {
      throw new Error('Unexpected GraphQL response while listing automated pull requests');
    }
    prs.push(...conn.nodes.filter(Boolean));
    if (!conn.pageInfo.hasNextPage) break;
    if (!conn.pageInfo.endCursor) {
      throw new Error('GraphQL pagination reported hasNextPage without endCursor');
    }
    cursor = conn.pageInfo.endCursor;
  }
  return prs;
}

async function checkRunnerVersion({ github, cloudInitPath, nowMs, runnerMaxAgeDays }) {
  const pinned = readPinnedRunnerVersion(cloudInitPath);
  const stableReleases = [];
  for (let page = 1; ; page++) {
    const { data } = await github.rest.repos.listReleases({
      owner: 'actions',
      repo: 'runner',
      per_page: 20,
      page,
    });
    if (!Array.isArray(data)) {
      throw new Error('Unexpected response while listing actions/runner releases');
    }
    let reachedPinned = false;
    for (const rel of data) {
      if (!rel || rel.draft || rel.prerelease) continue;
      const version = String(rel.tag_name || '').trim().replace(/^v/, '');
      if (!version) throw new Error('actions/runner release is missing tag_name');
      const cmp = compareSemver(version, pinned);
      stableReleases.push({ ...rel, version, cmp });
      if (cmp <= 0) reachedPinned = true;
    }
    if (reachedPinned || data.length < 20) break;
  }
  if (!stableReleases.length) {
    throw new Error('No stable releases found for actions/runner');
  }

  const latest = stableReleases.reduce((best, rel) =>
    (compareSemver(rel.version, best.version) > 0 ? rel : best));
  const newer = stableReleases.filter(rel => rel.cmp > 0);
  if (!newer.length) {
    return { pinned, latest: latest.version, stale: false };
  }

  let firstNewer = null;
  let firstNewerMs = Infinity;
  for (const rel of newer) {
    const publishedMs = Date.parse(rel.published_at);
    if (Number.isNaN(publishedMs)) {
      throw new Error(`Invalid published_at for actions/runner v${rel.version}: ${rel.published_at}`);
    }
    if (publishedMs < firstNewerMs) {
      firstNewerMs = publishedMs;
      firstNewer = rel;
    }
  }

  const ageMs = Math.max(0, nowMs - firstNewerMs);
  return {
    pinned,
    latest: latest.version,
    firstNewer: firstNewer.version,
    releaseDate: new Date(firstNewerMs).toISOString().slice(0, 10),
    url: latest.html_url || `https://github.com/actions/runner/releases/tag/v${latest.version}`,
    ageMs,
    stale: ageMs >= runnerMaxAgeDays * DAY_MS,
  };
}

module.exports = async function checkStalledPrs({
  github,
  context,
  core,
  now = new Date(),
  cloudInitPath = 'ci/runner-cloud-init.yaml',
  greenMaxAgeHours = 24,
  runnerMaxAgeDays = 14,
}) {
  const nowMs = now instanceof Date ? now.getTime() : Date.parse(now);
  if (Number.isNaN(nowMs)) throw new Error(`Invalid now timestamp: ${now}`);

  const prs = await listAutomatedPrs(github, context.repo);
  const runner = await checkRunnerVersion({ github, cloudInitPath, nowMs, runnerMaxAgeDays });

  const failingPrs = [];
  const greenUnarmedPrs = [];
  const greenCutoffMs = greenMaxAgeHours * HOUR_MS;

  for (const pr of prs) {
    const rollup = pr.commits?.nodes?.[0]?.commit?.statusCheckRollup;
    const state = rollup?.state ?? null;
    if (state === 'FAILURE' || state === 'ERROR') {
      const ageMs = parseAgeMs(pr.createdAt || pr.updatedAt, nowMs, `PR #${pr.number}`);
      failingPrs.push({ ...pr, state, ageMs });
    } else if (state === 'SUCCESS' && !pr.autoMergeRequest) {
      const ageMs = latestCheckAgeMs(rollup, pr.updatedAt || pr.createdAt, nowMs, `PR #${pr.number}`);
      if (ageMs >= greenCutoffMs) {
        greenUnarmedPrs.push({ ...pr, state, ageMs });
      }
    }
  }

  const runUrl = `${context.serverUrl || 'https://github.com'}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`;
  const hasFindings = failingPrs.length > 0 || greenUnarmedPrs.length > 0 || runner.stale;

  const lines = [];
  if (hasFindings) {
    lines.push('<strong>🟡 Daily package automation health check</strong>');
    if (failingPrs.length) {
      lines.push(`<strong>Failing automated PRs (${failingPrs.length}):</strong>`);
      for (const pr of failingPrs) {
        lines.push(`• ${link(pr.url, `#${pr.number} ${pr.title}`)} (${escape(pr.state.toLowerCase())}, ${formatAge(pr.ageMs)})`);
      }
    }
    if (greenUnarmedPrs.length) {
      lines.push(`<strong>Green automated PRs awaiting merge (${greenUnarmedPrs.length}):</strong>`);
      for (const pr of greenUnarmedPrs) {
        const suffix = pr.isDraft ? `, draft, ${formatAge(pr.ageMs)}` : `, ${formatAge(pr.ageMs)}`;
        lines.push(`• ${link(pr.url, `#${pr.number} ${pr.title}`)} (unarmed${suffix})`);
      }
    }
    if (runner.stale) {
      const detail = runner.firstNewer !== runner.latest
        ? `first newer release v${escape(runner.firstNewer)} on ${escape(runner.releaseDate)}, ${formatAge(runner.ageMs)} ago`
        : `released ${escape(runner.releaseDate)}, ${formatAge(runner.ageMs)} ago`;
      lines.push(
        `<strong>Stale runner pin:</strong> ci/runner-cloud-init.yaml pins ` +
        `${escape(runner.pinned)}, behind ${link(runner.url, `v${runner.latest}`)} (${detail}).`
      );
    }
    lines.push(link(runUrl, 'View run'));
  }

  const content = hasFindings ? lines.join('<br>') : '';
  core.setOutput('content', content);

  const summaryHtml = hasFindings
    ? content
    : `<strong>🟢 Daily package automation health check</strong><br>` +
      `No stalled automated PRs; runner pin ${escape(runner.pinned)} is current ` +
      `(latest: ${escape(runner.latest)}).`;
  await core.summary.addRaw(summaryHtml).write();

  return { failingPrs, greenUnarmedPrs, runner, content };
};
