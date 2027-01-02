# Cutting an Omarchy release

The release train runs from `bin/omarchy-release` on a workstation, with
`gh` signed in. The script pins the lockstep release packages (`omarchy`,
`omarchy-settings`, `omarchy-boot-systemd`), pushes branches and tags, and
starts the two workflows that build and move packages:

- **Build release candidate** (`.github/workflows/release-rc.yml`) builds the
  `omarchy`, `omarchy-settings`, and `omarchy-boot-systemd` pins on this
  repository's `rc` branch for both architectures and publishes them to `rc`,
  then carries the same files to `edge` when they are newer than what edge
  serves.
- **Promote channel** (`.github/workflows/promote.yml`) carries one channel
  into the next ([below](#promoting-a-channel)).

Both run on the bucket inside the same lock as merges, and each records who
started it and what it published, in its run summary and in the
[publish log](../README.md#read-the-publish-log).

`bin/omarchy-release` is the front door. A release train has three human
moments, each one command — and bare `omarchy-release` observes reality
(branches, pins, published channels, tags) and walks you to the next one:

```bash
bin/omarchy-release              # shepherd: status + guided next step
bin/omarchy-release start 4.0.2  # patch: branch v4-0-2 + staging PR
bin/omarchy-release start 4.6.0 --no-iso  # minor/major: promote edge -> rc, cut rc1 (build ISOs in CI)
bin/omarchy-release pick         # (patch) choose merged PRs to cherry-pick
bin/omarchy-release rc           # pin the next X.Y.ZrcN, build it into rc + edge
bin/omarchy-release rc --no-iso  # pin and publish packages only (build all 6 ISOs in CI below)
bin/omarchy-release ship         # tag, final pins built into rc, promote rc → stable,
                                 # draft GitHub release, ISO, website — one swoop
bin/omarchy-release doctor       # verify credentials/connections up front
```

`rc` and `ship` print each workflow run's URL and follow it to the end
(`--no-wait` starts it and returns). A failed run stops the command; fix the
cause and re-run it. To build the current pins again without cutting new
ones, run **Build release candidate** from the Actions tab, or:

```bash
gh workflow run release-rc.yml -R omacom/omarchy-pkgs
```

There are two kinds of train, and `start` is the only place a version is
typed:

- **Patch** (`4.0.2`): takes a subset of quattro by cherry-pick. `start`
  branches `v4-0-2` from the previous tag, `pick` lands fixes on it, and each
  `rc` pins the branch head as an untagged `4.0.2rcN`. The version comes from
  the branch name.
- **Minor/major** (`4.6.0`): takes everything, so it has no branch and follows
  quattro itself. Each `rc` tags quattro's tip `v4.6.0-rcN` upstream and pins
  from that tag; `start` cuts the first. The rc tags are what mark the train
  open. `ship` ships the newest candidate even if quattro has moved on since,
  and drafts its GitHub release with notes generated from the merged PRs,
  there being no staging PR.

Either way `ship` tags `vX.Y.Z` at the tested commit, which closes the
train.

## Arch mirrors and channel promotion

Shipping promotes all of rc to stable, so a minor/major usually carries edge
into rc first: RC testers then run the package set stable users will get.
`start` asks how much of it to carry: everything, nothing, or a list of
pkgbases. Carrying nothing keeps rc as it is, which suits a train opened right
after a promotion, when new edge packages should stay out of the RCs. Answer
up front with `--promote-edge`, `--promote-edge="omakade omacharts"` or
`--no-promote-edge`; `--yes` alone carries everything. Anything held back can
still be [promoted](#promoting-a-channel) later in the train. Every command is
idempotent — re-runs skip whatever is already done.

`ship` refuses to promote a commit no RC was cut from. It also waits for the
Arch mirrors of every architecture: stable packages are only promoted once
`stable-mirror.omarchy.org` and `arm-stable-mirror.omarchy.org` serve the
snapshots rc was tested on (each pair's `lastsync` stamps match).

Snapshots only move forward:

- **Feature RC (`edge → rc`)**: run `omarchy-mirror-sync-rc` on the x86_64
  mirror host and, with `/etc/omarchy-mirror/r2.env` sourced,
  `omarchy-mirror-promote-arm --from omarchy:omarchy-mirror-arm --to
  omarchy:omarchy-mirror-arm-rc` on the ARM mirror host. Both promote the
  tested `edge` snapshot server-side inside R2 via `omarchy-mirror-promote`.
  Confirm `rc-mirror.omarchy.org/lastsync` and
  `arm-rc-mirror.omarchy.org/lastsync` advanced before cutting the RC.
- **Patch RC**: leave both mirrors alone (rc and stable share the snapshot
  from the last ship).
- **Release day (`rc → stable`)**: run `omarchy-mirror-sync-stable-from-rc`
  on the x86_64 mirror host and, with `/etc/omarchy-mirror/r2.env` sourced,
  `omarchy-mirror-promote-arm --from omarchy:omarchy-mirror-arm-rc --to
  omarchy:omarchy-mirror-arm-stable` on the ARM mirror host, then `ship`.

Stable never syncs from upstream. If it is ever newer than rc, `ship` says
so: copying rc over it would roll stable back, so it gives the command that
copies stable's snapshot to rc by hand instead; test rc on that snapshot
before shipping. One exception: `ship` carries on past a failed ISO or website
step, and a later `ship` exits once stable holds the version and the GitHub
release exists. Finish a failed ISO or website step by hand.

## Building, signing, and publishing release ISOs

Use `--no-iso` on `start`, `rc`, or `ship` to publish packages first, then
build all 6 release ISOs (`x86_64`, `aarch64`, and `snapdragon`, each in global
and China presets) natively on Namespace from `omacom/omarchy-iso`'s `quattro`
branch:

```bash
gh workflow run build-release-isos.yml -R omacom/omarchy-iso --ref quattro \
  -f channel=rc -f version=4.6.0-rc2
```

For an RC, run `install-test.yml` and `upgrade-test.yml` in parallel against
the candidate and mirror snapshots that will ship (`install-test.yml` builds
its own channel test images). Require both workflows to pass before `ship`,
and rerun them if either the candidate or mirror snapshots change:

```bash
gh workflow run install-test.yml -R omacom/omarchy-iso --ref quattro -f channel=rc
gh workflow run upgrade-test.yml -R omacom/omarchy-iso --ref quattro -f to=rc
```

For a final release (`channel=stable`), run `install-test.yml` with
`-f channel=stable`; `upgrade-test.yml` only accepts `edge` or `rc`, so verify
the post-promotion upgrade path by running `omarchy update` on an install of
the previous stable release and confirming all three lockstep packages
(`omarchy`, `omarchy-settings`, `omarchy-boot-systemd` where installed)
upgrade to the new version.

Before downloading artifacts, clear or isolate `omarchy-iso/release/`:
`omarchy-iso-release --no-make` picks the newest matching file in `release/`
by modification time, and the workflow's `version` input only labels the
printed command. Download all 6 artifacts from the intended run (set `TMPDIR`
on disk when downloading in parallel so unpacking does not fill a RAM-backed
`/tmp`), confirm each build used the intended package version, and check every
ISO's SHA-256 against the build log and downloaded `.iso.sha256` file before signing.

Sign and upload all 6 locally with 1Password and `rclone`. ISO filenames use
the hyphenated version (`4.6.0-rc2`, not `4.6.0rc2`), and `bin/` must be on
`PATH`:

```bash
PATH="$PWD/bin:$PATH" ./bin/omarchy-iso-release --no-make --rc 4.6.0-rc2
PATH="$PWD/bin:$PATH" ./bin/omarchy-iso-release --no-make --rc --preset cn 4.6.0-rc2
PATH="$PWD/bin:$PATH" ./bin/omarchy-iso-release --no-make --rc --arch aarch64 4.6.0-rc2
PATH="$PWD/bin:$PATH" ./bin/omarchy-iso-release --no-make --rc --arch aarch64 --preset cn 4.6.0-rc2
PATH="$PWD/bin:$PATH" ./bin/omarchy-iso-release --no-make --rc --snapdragon 4.6.0-rc2
PATH="$PWD/bin:$PATH" ./bin/omarchy-iso-release --no-make --rc --snapdragon --preset cn 4.6.0-rc2
```

Drop `--rc` (and use `channel=stable`, `version=4.6.0`) for a final release.
Before updating the website or publishing the GitHub release notes, require
the stable install test and previous-stable `omarchy update` check to pass
(for a final release), and verify on both `https://iso.omarchy.org/` and
`https://iso.omarchy.cn/` that all 6 ISOs and their `.sig` and `.sha256`
sidecars return HTTP 200, each served ISO and `.sha256` sidecar match the
verified build digest, and each served `.sig` validates against that ISO. When shipping a final with `ship --no-iso`, update
the website download links after the 6 uploads are verified, because `--no-iso`
skips the website step and a later `ship` exits once stable packages and the
GitHub draft already exist.

## Promoting a channel

Run **Promote channel** (`.github/workflows/promote.yml`) from the Actions
tab. It works on the bucket directly, both architectures, and a publishing run
holds the publish lock from start to end. It records who ran it and what moved; see
[Promote a channel](../README.md#promote-a-channel) for what it holds back.

Carry what has landed on edge into rc, so RC testing runs against the
package set stable users will get:

```bash
gh workflow run promote.yml -R omacom/omarchy-pkgs -f direction="edge -> rc"
```

Ship the tested rc channel to stable, the release packages included:

```bash
gh workflow run promote.yml -R omacom/omarchy-pkgs -f direction="rc -> stable"
```

Add `-f dry_run=true` to see the plan first. When retiring a shadowed package
from `rc` or `stable` alongside rebuilt consumers, pass
`-f retire="<pkgbase-or-split-pkgname> ..."` so the retirement and promotion
pass link checks, world simulation, and database upload in one atomic write.

## The pin engine

The lockstep release packages (`omarchy`, `omarchy-settings`,
`omarchy-boot-systemd`) are marked `"pinned": true`. They build for `rc` only
by **Build release candidate**, which takes the pins from the `rc` branch and
sets `OMARCHY_RC_PINS=1`, and never build for `stable`: stable gets them by
promotion. A merge to `master` therefore cannot overwrite an RC in flight.

The same run carries rc's exact files into `edge`, so edge users run every RC
and final too. Like every publish, it skips a channel that already serves that
version or a newer one: a patch train's RC never takes edge back from a newer
train's. When `ship` merges the final pins to `master`, edge already serves
them and the merge's publish builds nothing.

The `omarchy`, `omarchy-settings`, and `omarchy-boot-systemd` packages are
released in lockstep, always built from the same upstream commit of
`omacom/omarchy`.

**Use `bin/omarchy-release`** — it drives the whole train across all four
repositories and calls the pin engine below for you.

`bin/omarchy-pkgs` is that engine, available directly for one-off pins and
debugging. It rewrites all three PKGBUILDs in lockstep (same `_tag`/`_commit`/
`pkgver`/`sha256sums`), validates ordering with `vercmp`, commits, and pushes
the current branch. Driven by `omarchy-release` it pins to the release branch
on the `rc` branch and orders against the rc channel; invoked directly it
targets the current branch and edge.

```bash
bin/omarchy-pkgs release v4.0.0          # Final release from the upstream v4.0.0 tag
bin/omarchy-pkgs release rc v4.0.0       # Newest upstream v4.0.0-rcN tag -> 4.0.0rcN
bin/omarchy-pkgs release beta v4.0.0     # Same for beta (alpha also supported)
bin/omarchy-pkgs release latest          # Newest upstream tag, rc/beta included (prompts)
bin/omarchy-pkgs release rc              # Untagged RC from the quattro tip, auto-numbered
bin/omarchy-pkgs release --commit abc123 --base 4.1.0   # Untagged RC from a commit
bin/omarchy-pkgs release ... --dry-run   # Show the plan; write nothing
bin/omarchy-pkgs release ... --no-push   # Full flow, local commit only (testing)
bin/omarchy-pkgs self-test               # Version normalization + ordering tests
```

## Versioning rules

- Finals are `X.Y.Z`; pre-releases are `X.Y.ZalphaN` / `X.Y.ZbetaN` /
  `X.Y.ZrcN` in the **attached** form only. pacman's vercmp orders
  `4.0.0alpha1 < 4.0.0beta1 < 4.0.0rc1 < 4.0.0`, but separator forms
  (`4.0.0.rc1`, `4.0.0_rc1`) sort **after** `4.0.0` and would strand users on
  the pre-release — the tooling normalizes upstream tags (`v4.0.0-rc1`,
  `v4.0.0-rc.1`, ...) to the attached form and refuses anything it cannot
  normalize. Upstream tags are cut on the quattro branch.
- `pkgrel` resets to 1 on every version change. Bump `pkgrel` by hand only to
  repackage the same source.
- `epoch` is never set by tooling. It is sticky forever; adding one is a
  human decision of last resort.

## Where releases land

- **RCs build for the rc channel.** RC testers and RC ISO installs run the real
  `omarchy` package against the package set stable users will actually get.
  Stable never sees an rc version; rc testers upgrade rc1 → rc2 → final
  naturally.
- **Finals build into rc, then the whole channel promotes.** After testing,
  the exact tested packages move forward:

```bash
gh workflow run promote.yml -R omacom/omarchy-pkgs -f direction="rc -> stable"
```

None of the release packages are on the `fast` ring, and `bin/omarchy-pkgs`
never touches stable — promotion is always this explicit step.
