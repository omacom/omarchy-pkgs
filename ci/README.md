# The x86_64 builder pool

x86_64 package builds run on DigitalOcean droplets that exist for one job
each, except `release-rc.yml` (`omarchy`, `omarchy-settings` and
`omarchy-boot-systemd`), which builds x86_64 on `namespace-profile-linux-amd64-4x16`.
aarch64 builds run on GitHub's `ubuntu-24.04-arm` runners, and aarch64
kernels on Namespace's Apple-backed runners (`package_runner` in
`helpers/package-metadata.sh`); neither needs anything here. Chromium is the
exception: its aarch64 build cross-compiles on a droplet too
(`package_build_host`).

## How it works

- **Jobs ask for a runner labelled `omarchy-builder`.** `build-pr.yml` builds
  x86_64 packages there, and so does the `rebuild` job in `publish.yml`.
  `chromium*` asks for `omarchy-builder-large` instead (`package_runner`), and
  gets a droplet of `LARGE_SIZES`: 64 vCPU and 128 GB, because its build was
  killed for memory on a 64 GB builder. Chromium's aarch64 build asks for the
  same pool and cross-compiles there. x86_64 kernels (`linux-*`) ask for it
  too, and build a third faster than on 32 vCPU. Each label is its own pool with its
  own cap: a large droplet never takes an ordinary job, and the reverse.
- **A controller creates one droplet per queued job.** `controller.sh` runs
  from a systemd timer every minute on a small always-on droplet (tag
  `omarchy-controller`). It polls GitHub for queued jobs with the label and
  creates droplets up to `MAX_DROPLETS`. It has no inbound endpoint.
- **A droplet runs one job and powers off.** `runner-cloud-init.yaml` installs
  Docker and the GitHub runner (verifying its pinned `linux-x64` tarball
  SHA-256 before extracting; obsolete `RUNNER_VERSION`, `RUNNER_SHA256`, and
  `CLOUD_INIT` env overrides are ignored with a warning in favor of the
  bundled template), starts it once with a single-use JIT configuration
  (`generate-jitconfig`), runs the job, and powers off, also when the runner
  download or startup fails. The controller removes any other failed droplet at
  `MAX_AGE_MINUTES`.
- **The controller deletes droplets** that are powered off, older than
  `MAX_AGE_MINUTES`, or still provisioning after `MAX_BOOT_MINUTES`, and
  replaces a stuck one in the same tick.
- **A circuit breaker stops droplet churn on broken boots.** If
  `RAPID_OFF_THRESHOLD` (default `5`) droplets are reaped as `status=off`
  within `RAPID_OFF_MAX_AGE_MINUTES` (default `4`, measured at reap time to
  include up to one minute of polling delay) over `RAPID_OFF_WINDOW_SECONDS`
  (default `1200`) while zero runners across both pools are busy, the
  controller pauses creating new droplets for `RAPID_OFF_COOLDOWN_SECONDS`
  (default `900`) while continuing to reap dead droplets. State lives next to
  `LOCK` (`${LOCK}.breaker`), resets automatically when any runner is busy or
  when the cooldown expires, and can be cleared early by removing that file.
- **Sizes and regions fall back.** Each tick tries every size in `SIZES`, in
  every region DigitalOcean lists it in stock. `REGIONS` only sets which
  regions go first. A refused create is logged with DigitalOcean's message.

Signing and upload happen in the `publish` job on a Namespace runner (`namespace-profile-linux-amd64-4x16`).

## Operate it

SSH to the controller droplet as root. It is the droplet tagged
`omarchy-controller` in the DigitalOcean account that pays for the builders;
the operators' keys were installed when it was created.

```bash
journalctl -u omarchy-controller -n 50 --no-pager   # What it is doing
journalctl -u omarchy-controller -f                 # Follow it
systemctl list-timers omarchy-controller.timer      # Is it ticking
```

| Log line | Meaning |
|---|---|
| `creating <name> (<size> in <region>)` | A queued job is getting a droplet |
| `<size> in <region> refused: <message>` | DigitalOcean refused; the next region or size is tried |
| `no size in '<sizes>' can be created in any region` | Every create was refused. Read the `refused:` lines above it for why: out of stock (add a size to `SIZES`), or the account's droplet limit |
| `at cap (<live>/<max>, <busy> busy) with <queued> queued` | `MAX_DROPLETS` is reached. Raise it if the queue is long |
| `deleting droplet <id> (status=<status> age=<n>m)` | Reaping a finished, old or stuck droplet |
| `circuit breaker open: ...` | Droplets are powering off within `RAPID_OFF_MAX_AGE_MINUTES` with no busy runners; creation is paused for `RAPID_OFF_COOLDOWN_SECONDS` (remove `/run/omarchy-controller/lock.breaker` to resume early after fixing the cause) |
| `circuit breaker closed: cooldown expired, resuming droplet creation` | Cooldown ended; the controller is creating droplets again |

Check the pool from anywhere:

```bash
gh api repos/omacom/omarchy-pkgs/actions/runners --jq \
  '"online \([.runners[]|select(.status=="online")]|length), busy \([.runners[]|select(.busy)]|length)"'
```

Jobs queued with no runner online for several minutes means the controller is
not creating droplets: read its journal. See what is waiting:

```bash
gh run list -R omacom/omarchy-pkgs --workflow build-pr.yml --status queued
```

Only x86_64 jobs use this pool, plus chromium's aarch64 build, which
cross-compiles on the large droplets. Any other queued aarch64 job is
waiting on GitHub's or Namespace's runners.

### Change settings

Edit `/etc/omarchy-controller.env` on the box. The next tick reads it.

| Setting | Default in `controller-box/controller.env.example` | |
|---|---|---|
| `MAX_DROPLETS` | 6 | Ordinary builders alive at once. The DigitalOcean account's droplet limit also applies |
| `SIZES` | `g5-32vcpu-64gb-50gb g5-32vcpu-128gb-50gb` | Tried in order |
| `LARGE_SIZES` | `g5-64vcpu-128gb-80gb` | Sizes for jobs labelled `omarchy-builder-large`, tried in order |
| `MAX_LARGE_DROPLETS` | 1 | Large builders alive at once, apart from `MAX_DROPLETS` |
| `REGIONS` | empty | Regions to try first; empty means any |
| `MAX_AGE_MINUTES` | 265 | Delete a droplet older than this. Must exceed the longest builder job `timeout-minutes` plus `MAX_BOOT_MINUTES` and teardown headroom; on existing controller boxes seeded with `200` in `/etc/omarchy-controller.env`, raise it to `265` first or remove the line after the controller pulls the new default |
| `MAX_BOOT_MINUTES` | 10 | Delete a droplet still provisioning after this |
| `RAPID_OFF_MAX_AGE_MINUTES` | 4 (`controller.sh` default) | Count a `status=off` droplet as a rapid failure when its age at reap time (including up to 1m polling delay) is at most this many minutes |
| `RAPID_OFF_WINDOW_SECONDS` | 1200 (`controller.sh` default) | Sliding window for counting rapid-off droplets (wide enough to trip single-slot pools like `MAX_LARGE_DROPLETS=1`) |
| `RAPID_OFF_THRESHOLD` | 5 (`controller.sh` default) | Rapid-off droplets within the window (with zero busy runners) that open the circuit breaker |
| `RAPID_OFF_COOLDOWN_SECONDS` | 900 (`controller.sh` default) | How long to pause droplet creation after the circuit breaker opens |
| `DO_SSH_KEYS` | Ryan, DHH and Emir's account key IDs (overridden when `DO_SSH_KEYS` is passed to `create.sh`) | Attached to every builder. Without one, DigitalOcean emails a root password per builder |

### Change the controller

Merge the change to `master`. The unit pulls `/opt/omarchy-pkgs` before every
tick, so a script change is live within a minute. The unit and timer files are
copies made when the box was created, so a changed or new one does nothing
until it is installed. After merging one, on the box:

```bash
cd /opt/omarchy-pkgs/ci/controller-box
cp *.service *.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable *.timer
systemctl restart *.timer
```

The globs take every unit, so a new one cannot be left out. They never remove
one: a unit deleted or renamed in the repository keeps running until it is
disabled and removed from `/etc/systemd/system` by hand. To see which installed
copies have drifted from the checkout:

```bash
cd /opt/omarchy-pkgs/ci/controller-box
for unit in *.service *.timer; do cmp -s "$unit" "/etc/systemd/system/$unit" || echo "$unit"; done
```

`tests/controller.sh` exercises every controller decision against canned API
responses. Run it before merging a change.

### Scheduled workflows

The box also keeps the repo's clock. GitHub's `on: schedule` started these
workflows 3 to 7 hours late and fired an hourly one about once every four
hours, so the sync and builder-image workflows have no GitHub cron (`check-shadowed.yml`
and `simulate-world.yml` retain their GitHub `on: schedule` as a backstop). A
systemd timer per schedule runs `ci/dispatch.sh <name>`, which starts the
workflow with `workflow_dispatch` on `master`.

| Timer | UTC | Starts |
|---|---|---|
| `omarchy-dispatch-sync-five-minute` | every five minutes | `sync-upstream.yml`, `cadence=five-minute` |
| `omarchy-dispatch-sync-hourly` | every hour at :35 | `sync-upstream.yml`, `cadence=hourly` |
| `omarchy-dispatch-sync-six-hourly` | 00:20, 06:20, 12:20, 18:20 | `sync-upstream.yml`, `cadence=six-hourly` |
| `omarchy-dispatch-sync-rebuilds` | every hour at :50 | `sync-rebuilds.yml` |
| `omarchy-dispatch-builder-images` | 04:23 | `builder-images.yml` |
| `omarchy-dispatch-check-shadowed` | every two hours at :15 | `check-shadowed.yml`, `scheduled=true` |
| `omarchy-dispatch-simulate-world` | every four hours at :17 | `simulate-world.yml`, `scheduled=true` |
| `omarchy-rebuilds-on-mirror-sync` | every five minutes from :02 | `sync-rebuilds.yml`, when `mirror.omarchy.org` or `arm-mirror.omarchy.org`'s `lastsync` moved (`dispatch-on-mirror-sync.sh`) |

```bash
systemctl list-timers 'omarchy-*'                           # Next and last run
journalctl -u 'omarchy-dispatch@*' -n 20 --no-pager         # Recent dispatches
journalctl -u omarchy-rebuilds-on-mirror-sync -n 20 --no-pager  # Mirror-sync dispatches
systemctl start omarchy-dispatch@sync-hourly                # Dispatch one now
```

A failed dispatch leaves the unit failed (`systemctl --failed`) with
GitHub's response in its journal. A 403 means `GITHUB_TOKEN` lost Actions
write.

To add or move a schedule, add its name to the `case` in `dispatch.sh` and a
timer to `controller-box/`, then install it as in *Change the controller*.

### Reach a builder

Operators can SSH to a builder as root while it lives. It powers off after its
one job.

### Clean up by hand

The controller reaps on its own. To do it manually, delete droplets tagged
`omarchy-builder` in the DigitalOcean account.

## Stand up a controller

```bash
DIGITALOCEAN_TOKEN=<account that pays for builders> GITHUB_TOKEN=<fine-grained PAT> \
  DO_SSH_KEYS='[<account ssh key id>]' REPO=omacom/omarchy-pkgs ci/controller-box/create.sh
```

- The GitHub PAT is fine-grained and scoped to this repository: Actions read
  and write (to dispatch the scheduled workflows), Administration read and
  write (for runner JIT configurations and removing unused runners).
- The DigitalOcean token is written into the box's env file, so it is the
  account that pays. It needs ssh_key:read to attach `DO_SSH_KEYS`; without
  it every create is refused with 403.
- `DO_SSH_KEYS` is required (unless it is unset and `SSH_KEYS` is set) and
  must be a non-empty JSON array of positive integer SSH key IDs or literal
  colon-separated MD5 fingerprints registered with the DigitalOcean account
  (list them with `doctl compute ssh-key list`). By default it attaches to
  both the controller droplet (granting root SSH access) and every builder
  via `/etc/omarchy-controller.env`. To use a separate key list for the
  controller droplet, pass `SSH_KEYS` alongside `DO_SSH_KEYS`; if
  `DO_SSH_KEYS` is unset, `SSH_KEYS` sets only the controller droplet keys
  and keeps the example `DO_SSH_KEYS` defaults in `/etc/omarchy-controller.env`.
  An exported empty `DO_SSH_KEYS=` or `SSH_KEYS=` still counts as set and
  fails validation.
- `ADMIN_GITHUB_USERS` names whose GitHub SSH keys get root on the box and
  the builders. Set it; the default is a fixed list in `create.sh`. Every
  listed user must have at least one GitHub SSH key.
- The script refuses to create a second controller.
