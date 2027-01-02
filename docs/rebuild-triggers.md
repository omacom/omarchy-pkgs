# Rebuild triggers

```bash
bin/sync-rebuilds                       # Bump every async rebuild_on package whose dependencies moved
bin/sync-rebuilds --in-pr               # Bump rebuild_in_pr packages against local pkgbuilds/ in a PR
bin/sync-rebuilds quickshell-git        # Update specific packages
bin/sync-rebuilds --self-test           # Run the regression tests
```

Some packages have to be rebuilt when something they link against changes, even though nothing in their own source moved. A Qt private-API consumer is the usual case: `Qt_6_PRIVATE_API` symbols are not covered by the soname, so a qt6-base point release can leave an installed binary unable to resolve a symbol at startup, and pacman upgrades Qt out from under it because the dependency is unversioned. The package still builds from the same git commit, so its version alone would not trigger a rebuild.

A package names those dependencies in `.omarchy/package.json`:

```json
{ "source": "local", "rebuild_on": ["qt6-base", "qt6-declarative", "qt6-wayland"] }
```

`bin/sync-rebuilds` reads each named package's version from the official
repositories for every architecture a merge builds (`CI_ARCHES` in
`helpers/paths.sh`, both by default) that the package supports and compares
it to `rebuilt_against`. Records are kept per architecture because Arch and
Arch Linux ARM can carry different dependency versions. pkgrel is bumped once
when any recorded version moves; that one source revision is then built for
each architecture by the PR that carries the bump.

The bump is the point of the command, and it has to land in git rather than in the builder. A rebuild that reuses the published version string produces a package pacman will never offer anyone, so rebuilding without a version change would ship nothing. Bumping pkgrel needs no other change: the PR that carries the bump builds the package, and the merge publishes it.

Exact literal version pins (`depends` and `depends_<arch>`) for moved triggers are updated alongside `pkgrel`, and each package's `PKGBUILD` and `.omarchy/package.json` are staged and replaced together. If a shared `depends` pin disagrees across architectures or a recipe evaluates to a stale effective pin after rewriting, the package bump is refused and its files are left untouched.

The bumped version is checked against the published one as well as the checked-in one, and refused when pacman would not order it higher. The checked-in version is not the floor; what a user already has is, and a checkout that has fallen behind the repository can otherwise be bumped to something that loses to the package it means to replace. For non-`--in-pr` runs, the `stable` floor check is skipped with a warning when `stable` cannot be read, while an unreadable `edge` database refuses the bump (`--in-pr` runs offline and skips both published database checks and the published floor check).

x86_64 versions are read from the local pacman database, so the workflow runs
in an Arch container pointed at `mirror.omarchy.org`, the same mirror as the
x86_64 builder. aarch64 versions are read directly from the live Arch Linux ARM
repository database, which is also what the ARM builder uses. Testing and
staging repositories do not count. A legacy flat `rebuilt_against` record is
read as x86_64 and is migrated naturally the next time a rebuild is needed.

A dependency this repository carries for an architecture (a recipe here that builds for edge on it, such as aquamarine on aarch64) shadows the distribution's, because the builder lists `[omarchy]` first. Its version is the recipe's, and it counts only once edge publishes that version: until then the builder still links against the previous one, so dependents are left alone for that run. The same holds in reverse after a shadowed recipe is removed: until `unpublish.yml` clears it from `edge`, dependents are skipped instead of being bumped against the official repository. An unreadable `edge` database fails the package bump so runs never fall through to official versions while a shadow is still served.

## The workflow

`sync-rebuilds.yml` runs `bin/sync-rebuilds` within five minutes of each edge mirror sync, and every hour as a backstop, and opens one PR per
package on `auto/sync-rebuilds-<package>` through `package-prs.yml`. By default
auto-merge is enabled and each PR lands once `result`, `self-tests` and
`build-isolation` pass, and the merge publishes. A rebuild that fails stays an
open red PR for a maintainer without holding back the others.

Packages that set `"rebuild_in_pr": true` in `.omarchy/package.json` (such as
`linux-omarchy-dtbs` and `linux-omarchy-efi-signed`) are skipped by scheduled
`sync-rebuilds` runs and are never deferred by `world-sim` on `edge`. Instead,
any PR that advances one of their local `rebuild_on` triggers bumps them in the
same PR (`bin/sync-rebuilds --in-pr`, enforced by `tests/in-pr-rebuilds.py`).
`build-pr.yml` groups the coupled chain into one ordered `bin/build` job
(`linux-omarchy-aarch64` -> `linux-omarchy-dtbs` -> `linux-omarchy-efi-signed`,
or `linux-omarchy-dtbs` -> `linux-omarchy-efi-signed` on DTB-only PRs), uploads
separate per-package artifacts and indexes, and `publish.yml` signs and
publishes the whole set in one atomic `edge/aarch64` database update.

On `auto/sync-rebuilds`, `"review": true` only holds rebuild-only packages
(those with no upstream watch or `.omarchy/upstream.sh` hook) and recipes in
`EFI_PACKAGES`. For non-EFI packages that also track an upstream release (such
as `mesa`, `intel-media-driver`, and `aurora-fwextract`), `"review": true`
gates upstream version bumps in `sync-upstream`, while pure dependency rebuilds
(unchanged upstream sources and checksums) open ready and auto-merge once green
so soname bumps never stall in draft and break `edge`. Rebuild-only reviewed
packages and `EFI_PACKAGES` open as drafts without auto-merge; marking a
non-EFI rebuild-only PR **Ready for review** arms auto-merge, while EFI-signed
recipes and their coupled upstream triggers are excluded from
`auto-merge-pr.cjs` and always require a manual merge. A newer rebuild turns a
ready reviewed PR back into a draft and takes auto-merge off
(`hold-reviewed-pr.sh`) before pushing the update.
