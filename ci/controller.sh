#!/bin/bash
# Droplet-per-job controller for the omarchy-builder runner pool.
#
# Run from a systemd timer every minute on a small always-on droplet. No
# inbound endpoint: it polls GitHub for queued jobs wanting our label, creates
# one ephemeral droplet per job (up to MAX_DROPLETS), and deletes droplets
# that have powered off, exceeded MAX_AGE_MINUTES, or are still provisioning
# after MAX_BOOT_MINUTES. The reaper does not
# trust its own bookkeeping: it lists by tag and acts on what DigitalOcean
# reports.
#
# Talks to both APIs with curl. No doctl: its saved contexts silently choose
# an account; a token in the environment cannot. Needs curl and jq.
#
# Environment:
#   DIGITALOCEAN_TOKEN   DO API token for the account that pays for droplets
#   GITHUB_TOKEN         fine-grained PAT: Actions read, Administration write
#                        (dispatch.sh, on the same box, also needs Actions write)
#   REPO                 owner/name
set -euo pipefail

REPO=${REPO:?owner/name}
: "${DIGITALOCEAN_TOKEN:?}" "${GITHUB_TOKEN:?}"
LABEL=${LABEL:-omarchy-builder}
TAG=${TAG:-omarchy-builder}
# Sizes to try, in order, in any region DigitalOcean lists them in stock. A
# size can sell out in a region for hours; the create is then refused with
# 422 and the next region, then the next size, is tried. REGIONS only orders
# the regions tried first. SIZE and REGION, if set, are one-item lists.
SIZES=${SIZES:-${SIZE:-g5-32vcpu-64gb-50gb g5-32vcpu-128gb-50gb}}
# The large pool: jobs that ask for LARGE_LABEL get droplets of LARGE_SIZES,
# at most MAX_LARGE_DROPLETS at once. package_runner sends chromium* there,
# because its build was killed for memory on a 64 GB builder. The label is
# fixed, since package_runner names it too. Large droplets carry it as a
# second tag. Each pool has its own cap, so idle droplets of one pool never
# hold back the other's jobs.
LARGE_LABEL=omarchy-builder-large
LARGE_SIZES=${LARGE_SIZES:-g5-64vcpu-128gb-80gb}
MAX_LARGE_DROPLETS=${MAX_LARGE_DROPLETS:-1}
REGIONS=${REGIONS:-${REGION:-}}
IMAGE=${IMAGE:-ubuntu-24-04-x64}
MAX_DROPLETS=${MAX_DROPLETS:-4}
# Must stay above the longest workflow timeout-minutes on omarchy-builder*
# runners (240m in publish.yml) plus headroom for boot, registration, and
# teardown; enforced by tests/controller.sh.
MAX_AGE_MINUTES=${MAX_AGE_MINUTES:-265}
# A droplet DigitalOcean still reports as "new" this long after creation is
# stuck provisioning. Left alone it counts as a runner booting, and holds a
# queued job until MAX_AGE_MINUTES.
MAX_BOOT_MINUTES=${MAX_BOOT_MINUTES:-10}
# Runner version and SHA-256 live in runner-cloud-init.yaml.
BUNDLED_CLOUD_INIT=$(dirname "${BASH_SOURCE[0]}")/runner-cloud-init.yaml
# Operator public keys authorized on every builder (JSON array of strings).
# The box's env file carries them; empty means no root login.
SSH_KEYS_JSON=${SSH_KEYS_JSON:-[]}
# DigitalOcean account SSH key IDs or fingerprints attached at creation (JSON
# array). A droplet created with none gets a root password that DigitalOcean
# emails to the token's owner, once per builder. Attaching one needs the
# ssh_key:read scope on DIGITALOCEAN_TOKEN; without it every create is
# refused with 403.
DO_SSH_KEYS=${DO_SSH_KEYS:-[]}
LOCK=${LOCK:-/tmp/omarchy-controller.lock}

log() { echo "$(date '+%F %T') $*"; }

# The only two places the outside world is touched. The self-test overrides
# both, so every decision below is exercised against canned responses. Every
# request is bounded and none is retried: the timer runs the next tick a
# minute later, and a retried create could start a second droplet.
do_api() { # do_api <path> [curl args...]
  local path=$1; shift
  # --fail-with-body: a refused create still prints why.
  curl -sS --fail-with-body --connect-timeout 10 --max-time 30 \
    -H "Authorization: Bearer $DIGITALOCEAN_TOKEN" \
    -H "Content-Type: application/json" "https://api.digitalocean.com/v2/$path" "$@"
}
gh_api() { # gh_api <path> [curl args...]
  local path=$1; shift
  curl -fsS --connect-timeout 10 --max-time 30 -H "Authorization: Bearer $GITHUB_TOKEN" \
    -H "Accept: application/vnd.github+json" "https://api.github.com/$path" "$@"
}

# --- reap ------------------------------------------------------------------
# Keep the tick's one snapshot of the pool in TICK_DROPLETS, each droplet
# marked .reap when it is off, over MAX_AGE_MINUTES, or still provisioning
# after MAX_BOOT_MINUTES, in exact seconds. One jq run over the whole list, so
# a timestamp it cannot read fails the tick rather than drop that droplet from
# the counts. Delete the marked ones, carrying on past a failure; a droplet
# already gone counts as deleted, and a deleted one leaves the snapshot.
reap() {
  local list doomed id status age response failed=0
  list=$(do_items "droplets?tag_name=$TAG" droplets) || return 1
  list=$(jq -sc --argjson now "$(date +%s)" \
    --argjson max_age "$((MAX_AGE_MINUTES * 60))" --argjson boot "$((MAX_BOOT_MINUTES * 60))" '
    map(.secs = ($now - (.created_at | fromdateiso8601))
      | .reap = (.status == "off" or .secs > $max_age or (.status == "new" and .secs > $boot)))[]' \
    <<< "$list") || return 1
  TICK_DROPLETS=$list
  doomed=$(jq -r 'select(.reap) | "\(.id) \(.status) \(.secs / 60 | floor)"' <<< "$list") || return 1
  while read -r id status age; do
    [[ -n $id ]] || continue
    log "deleting droplet $id (status=$status age=${age}m)"
    if response=$(do_api "droplets/$id" -X DELETE) ||
       jq -e '.id == "not_found"' <<< "$response" >/dev/null 2>&1; then
      TICK_DROPLETS=$(jq -c --argjson id "$id" 'select(.id != $id)' <<< "$TICK_DROPLETS") || return 1
    else
      log "deleting droplet $id failed: $response"
      failed=1
    fi
  done <<< "$doomed"
  return "$failed"
}

# --- demand ----------------------------------------------------------------
# Emit every item, including later pages. Keep API failures fatal so a failed
# query cannot look like an empty list.
api_items() { # api_items <do_api|gh_api> <page size> <path> <key>
  local api=$1 size=$2 path=$3 key=$4 page=1 response count separator="?"
  [[ $path != *"?"* ]] || separator="&"
  while :; do
    response=$("$api" "${path}${separator}per_page=$size&page=$page") || return 1
    count=$(jq -er --arg key "$key" '.[$key] | arrays | length' <<< "$response") || return 1
    jq -c --arg key "$key" '.[$key][]' <<< "$response" || return 1
    (( count == size )) || break
    ((page += 1))
  done
}
gh_items() { api_items gh_api 100 "$@"; }
do_items() { api_items do_api 200 "$@"; }

# Every queued job, once: one line per job, its id and labels as JSON.
queued_job_labels() {
  local status runs run
  # A workflow can be in progress while most of its matrix is still queued.
  runs=$(
    for status in queued in_progress; do
      gh_items "repos/$REPO/actions/runs?status=$status" workflow_runs || exit 1
    done
  ) || return 1
  jq -r '.id' <<< "$runs" | sort -u |
  while read -r run; do
    gh_items "repos/$REPO/actions/runs/$run/jobs" jobs |
      jq -c 'select(.status=="queued") | {id, labels}' || return 1
  done | sort -u
}

# Queued jobs that want LABEL. A tick scans GitHub once (TICK_QUEUE, local to
# controller_tick) and counts each pool from it. Outside a tick, scan now.
queued_jobs() {
  local jobs
  if [[ -n ${TICK_QUEUE+set} ]]; then jobs=$TICK_QUEUE; else jobs=$(queued_job_labels) || return 1; fi
  jq -s --arg l "$LABEL" '[.[] | select(.labels | index($l))] | length' <<< "$jobs"
}

# One pool's droplets in reap's snapshot, as "<live> <ready>". Every one left
# is live and takes a slot, one whose delete failed included. Ready ones can
# hold a runner: not powered off and not stuck provisioning. An over-age one
# whose delete failed still counts, since its runner may be busy. A droplet
# tagged LARGE_LABEL is in the large pool; every other one, including those
# created before the large pool existed, is in the default pool.
pool_droplets() { # pool_droplets <label>
  jq -rs --arg large "$LARGE_LABEL" --arg label "$1" '
    map(select(((.tags // [] | index($large)) != null) == ($label == $large)))
    | "\(length) \(map(select(.status != "off" and (.status != "new" or (.reap | not)))) | length)"' \
    <<< "$TICK_DROPLETS"
}

busy_runners() {
  gh_items "repos/$REPO/actions/runners" runners |
    jq -s --arg l "$LABEL" '[.[] | select(.busy) | select(any(.labels[]; .name == $l))] | length'
}

# --- capacity --------------------------------------------------------------
# "size region" lines to try, best first: SIZES order, then REGIONS order,
# then every other region where DigitalOcean lists the size in stock.
candidates() {
  local catalog
  catalog=$(do_items sizes sizes) || return 1
  jq -rs --arg sizes "$SIZES" --arg regions "$REGIONS" '
    ($regions | split(" ") | map(select(length > 0))) as $pref
    | INDEX(.slug) as $by
    | $sizes | split(" ") | map(select(length > 0)) | .[]
    | . as $size | $by[$size] // {} | select(.available == true)
    | .regions as $in
    | (($pref | map(select(. as $r | $in | index($r)))) + ($in - $pref))[]
    | "\($size) \(.)"' <<< "$catalog"
}

# --- create ----------------------------------------------------------------
# Built once per tick by the first create; a refused pair is dropped from it.
CANDIDATES=""
create_droplet() {
  local ssh_keys token userdata name size region body response
  if [[ -n ${RUNNER_VERSION:-} || -n ${RUNNER_SHA256:-} ]]; then
    log "ignoring RUNNER_VERSION/RUNNER_SHA256 from environment; runner pin lives in $BUNDLED_CLOUD_INIT"
  fi
  if [[ -n ${CLOUD_INIT:-} && $CLOUD_INIT != "$BUNDLED_CLOUD_INIT" ]]; then
    log "ignoring CLOUD_INIT ($CLOUD_INIT) from environment; using bundled $BUNDLED_CLOUD_INIT"
  fi
  if [[ ! -f $BUNDLED_CLOUD_INIT || ! -r $BUNDLED_CLOUD_INIT ]]; then
    log "cloud-init template $BUNDLED_CLOUD_INIT is unreadable, so no droplet is created"
    return 1
  fi
  if ! ssh_keys=$(jq -cen --argjson k "$SSH_KEYS_JSON" '$k | select(type == "array" and all(type == "string"))' 2>/dev/null); then
    log "SSH_KEYS_JSON is not one JSON array of strings, so no droplet is created"
    return 1
  fi
  [[ -n $CANDIDATES ]] || CANDIDATES=$(candidates) || return 1
  # Checked here, not left to errexit: pool_tick calls this in an || list,
  # where errexit is off, and a droplet without a token never registers.
  if ! token=$(gh_api "repos/$REPO/actions/runners/registration-token" -X POST | jq -er '.token | select(length > 0)'); then
    log "no runner registration token from GitHub, so no droplet is created"
    return 1
  fi
  # Literal replacement: sed would read & and \ in a key as commands.
  userdata=$(jq -Rrs --arg repo "$REPO" --arg token "$token" --arg labels "$LABEL" --arg keys "$ssh_keys" '
    split("__REPO__") | join($repo) | split("__RUNNER_TOKEN__") | join($token)
    | split("__RUNNER_LABELS__") | join($labels) | split("__SSH_KEYS_JSON__") | join($keys)' \
    "$BUNDLED_CLOUD_INIT") || return 1
  name="$TAG-$(date +%s)-$RANDOM"
  while read -r size region; do
    [[ -n $size ]] || continue
    body=$(jq -n --arg name "$name" --arg region "$region" --arg size "$size" --arg image "$IMAGE" \
      --arg tag "$TAG" --arg ud "$userdata" --argjson keys "$DO_SSH_KEYS" \
      --arg label "$LABEL" \
      '{name:$name, region:$region, size:$size, image:$image, tags:([$tag, $label] | unique), user_data:$ud, ssh_keys:$keys, monitoring:false}')
    log "creating $name ($size in $region)"
    if response=$(do_api droplets -X POST -d "$body"); then
      jq -r '"created droplet \(.droplet.id)"' <<< "$response"
      return 0
    fi
    # Only DigitalOcean's 422 refusal (out of stock, droplet limit) moves on.
    # A timeout or a 5xx may have created the droplet, which the next tick
    # counts.
    if ! jq -e '.id == "unprocessable_entity"' <<< "$response" >/dev/null 2>&1; then
      log "creating $name failed: $response"
      return 1
    fi
    log "$size in $region refused: $(jq -r .message <<< "$response" 2>/dev/null || echo "$response")"
    CANDIDATES=$(grep -Fvx "$size $region" <<< "$CANDIDATES" || true)
  done <<< "$CANDIDATES"
  # Every size refused everywhere: the rest of this tick's creates would be too.
  log "no size in '$SIZES' can be created in any region"
  return 1
}

# One pool's tick. LABEL, SIZES and CANDIDATES are local here, so the
# functions it calls see this pool's values. It returns 1 when a query or a
# create failed. controller_tick calls it in an || list, where errexit is
# off, so every failure is checked here.
pool_tick() { # pool_tick <label> <sizes> <max droplets>
  local LABEL=$1 SIZES=$2 max=$3 CANDIDATES=""
  local queued counts live ready busy available need room
  queued=$(queued_jobs) || return 1
  (( queued > 0 )) || return 0
  counts=$(pool_droplets "$LABEL") || return 1
  read -r live ready <<< "$counts"
  busy=$(busy_runners) || return 1
  # A ready droplet whose runner is busy is spoken for. Only droplets still
  # booting or listening can absorb a queued job.
  available=$(( ready - busy )); (( available < 0 )) && available=0
  need=$(( queued - available ))
  (( need > 0 )) || return 0
  room=$(( max - live ))
  (( need > room )) && need=$room
  if (( need <= 0 )); then
    log "at cap ($live/$max, $busy busy) with $queued queued for $LABEL"
    return 0
  fi
  local i
  for (( i = 0; i < need; i++ )); do create_droplet || return 1; done
}

# The default pool goes first, so a slow or failing large create never
# delays ordinary builds. Both pools are tried even when reap or the first
# pool fails, and the tick fails after, so the unit shows it.
controller_tick() {
  local failed=0 TICK_QUEUE TICK_DROPLETS
  reap || failed=1
  # Without the snapshot no pool can be counted.
  [[ -n ${TICK_DROPLETS+set} ]] || return 1
  TICK_QUEUE=$(queued_job_labels) || return 1
  pool_tick "$LABEL" "$SIZES" "$MAX_DROPLETS" || failed=1
  pool_tick "$LARGE_LABEL" "$LARGE_SIZES" "$MAX_LARGE_DROPLETS" || failed=1
  return "$failed"
}

if [[ "${CONTROLLER_LIBRARY_ONLY:-}" != 1 ]]; then
  exec 9>"$LOCK"; flock -n 9 || exit 0
  controller_tick
fi
