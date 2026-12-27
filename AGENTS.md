# Instructions for agents

Read `README.md` first for how packages build, reach users, and promote across channels. For writing and shell style, follow `AGENTS.md` in `omacom/omarchy`. Deeper references live in `docs/builds.md`, `docs/releases.md`, `docs/upstream-sources.md`, and `docs/kernel-modules.md`.

## Before opening a PR

- Check open and recently merged PRs before changing a package. Packages with `.omarchy/` tracking update automatically via `Sync Upstream`, so avoid hand-bumping them unless urgent.
- Run the fast checks locally before pushing: `python3 tests/recipe-hygiene.py`, `tests/pinned-sources.sh`, `tests/package-metadata.sh`, `tests/pkgname-unique.sh`, and `tests/pgp-keys-vendored.sh` (plus `bin/release-owners --check` on Arch).
- PR CI runs build tooling from `master` and takes only `pkgbuilds/` from the PR. Prove changes to `build/`, `bin/`, or `helpers/` locally with `bin/build --package <name>` and the relevant scripts under `tests/` (or `tests/run-self-tests.py` in an Arch container).
- Only eligible non-draft bot package PRs into `master` auto-merge when green (see `README.md`). Human and vouched PRs require a maintainer to merge them.
- This repository curates packages Omarchy ships or supports on target hardware. Do not submit unrequested third-party apps without a clear Omarchy use case, and include `.omarchy/` metadata (`docs/upstream-sources.md`) and `release/owners.json` when adding a package.

## Packaging and recipe hygiene

- Bump `pkgver` or `pkgrel` forward whenever any packaged input changes, including patches, configs, hooks, or `.install` files. A change without a version bump does not rebuild, and lowering a version breaks forward-only publishing and `pacman -Syu`. Never introduce or bump `epoch` without an explicit reason in the PR because it is permanent.
- Pin all upstream sources to release tags or assets with checksums, or to commit SHAs — never mutable branch archives (`main.tar.gz`, `/archive/refs/heads/`, `/latest/`) or unpinned build-time `pip`/`npm` fetches.
- Rename generic source filenames (for example `"$pkgname-$pkgver.tar.gz::..."`) so shared `SRCDEST` builds never collide. Update checksums for every `source` and `source_<arch>` array, and never use `'SKIP'` on HTTP(S) non-signature sources.
- Do not use `$startdir`, and remove unused top-level `*.patch` or `*.install` files (`tests/recipe-hygiene.py` rejects both).
- List editable `/etc/*` config files in `backup=()` without a leading slash (for example `backup=('etc/foo.conf')`) so upgrades preserve user changes. Keep `.install` hooks idempotent, safe in chroot/offline image builds where systemd is not running, and never operate on user-writable paths as root.
- Put package-local tests in an executable `pkgbuilds/<pkg>/test.sh` (not stray `test-*.sh` files), invoke any `pkgbuilds/<pkg>/tests/test_*.py` suites from it, and ensure `check()` fails if zero tests run (for example `ctest --no-tests=error`).

## Ownership and replacements

- Any recipe that adds or changes `pkgname`, `pkgbase`, `provides`, `replaces`, or `arch` must update `release/owners.json`. Run `bin/release-owners <package>` on Arch and commit the result; never edit directory entries by hand.
- Never add or widen an `approved` entry in `release/owners.json` on your own; it bypasses the ownership check that prevents one directory from taking over another package's name (and lets `replaces=` swap installed packages on `pacman -Syu`). Explain any new `provides=`, `replaces=`, or `conflicts=` upgrade impact in the PR description for maintainer review.

## Kernels, DTBs, and hardware

- Read `docs/kernel-modules.md` before proposing a new signed out-of-tree kernel module. Get maintainer approval on an issue before opening a PR that adds a prebuilt module.
- Put pure Device Tree patches in `pkgbuilds/linux-omarchy-dtbs` so they ship without a full kernel rebuild. Keep board-specific quirks out of shared SoC `.dtsi` files.
- Keep `linux-omarchy`, `linux-omarchy-eevdf`, and `linux-omarchy-muqss` in parity for hardware quirks, security fixes, and non-scheduler config changes, or explain why they differ.
- Any PR that bumps `pkgver`, `pkgrel`, or `epoch` in `linux-omarchy`, `linux-omarchy-eevdf`, `linux-omarchy-muqss`, or `linux-omarchy-aarch64` must also bump its paired `linux-omarchy*-modules` recipe (and rewrite the x86 kernel pins) in the same PR so `edge` users are never stranded; driver-only updates touch only `linux-omarchy*-modules`.
- When adding a kernel patch, enable any required `CONFIG_*` options and scope DMI/PCI/USB/ACPI/DT quirks tightly so unrelated machines are unaffected.
- Do not change global boot-time defaults (CPU/IO governors, preemption, THP/zswap, LSM/lockdown) without bare-metal before/after measurements and a reason runtime opt-in is not enough.
- Install OEM firmware files `.xz`-compressed (under `/usr/lib/firmware/`) so they do not conflict with or outrank upstream `linux-firmware`'s `.zst` files.

## Signing keys

- Builds never fetch source-signing PGP keys from the network (`gpg --recv-keys`, `--receive-keys`, `--locate-keys`, or key downloads) in `build/`, `bin/build`, `helpers/`, workflows, or any `PKGBUILD`.
- Vendor every fingerprint in `validpgpkeys` at `pkgbuilds/<package>/keys/pgp/<FINGERPRINT>.asc` from the upstream owner's site or WKD, verified against upstream's published fingerprint (`tests/pgp-keys-vendored.sh` enforces this). Never drop an existing `.sig`/`.sign` check without equivalent authentication.
- `bin/refresh-pgp-keys` (run daily by `refresh-pgp-keys.yml`) is the only place that reads keyservers or WKD outside builds; commit its updates in their own PR and keep revoked keys revoked.
- The only allowed build-time key fetches are in `build/Dockerfile` when building the builder image itself (Omarchy's pinned WKD key plus `archlinux-keyring` / Arch Linux ARM keyrings).

## Workflows and automation

- Set explicit least-privilege `permissions:`, use `persist-credentials: false` on `actions/checkout` when not pushing, reference external actions by exact version tags pinned in `.github/workflows/actions.lock` (keep `./.github/actions/upload-packages` in `build-pr.yml` so PR builds run the base checkout; pin external reusable workflows to full commit SHAs), and pass `${{ }}` values through `env:` instead of interpolating them into `run:` scripts.
- After changing workflows or `.github/actions/`, run `gh actions-lock --ignore-local-actions` and commit `.github/workflows/actions.lock` in the same commit. Validate workflow and script edits with `jactionlint`, `shellcheck`, and `tests/workflow-quoting.py` (plus `node --test` for `.github/scripts/` tests under `tests/`). Do not check out or run untrusted PR code under `pull_request_target` or `workflow_run` with secrets.
