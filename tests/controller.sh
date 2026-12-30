#!/bin/bash
# Self-test for ci/controller.sh: every decision, no cloud.
#
# The controller's two API functions are overridden with canned responses and
# a recorder, then each scenario asserts which creates and deletes it issued.
# Scenarios set variables that the sourced controller reads.
# shellcheck disable=SC2034
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")

TEST_DIR=$(mktemp -d)
trap 'rm -rf "$TEST_DIR"' EXIT
export REPO=o/r DIGITALOCEAN_TOKEN=x GITHUB_TOKEN=x
export LOCK="$TEST_DIR/controller.lock"
unset MAX_AGE_MINUTES MAX_BOOT_MINUTES RAPID_OFF_MAX_AGE_MINUTES RAPID_OFF_WINDOW_SECONDS RAPID_OFF_THRESHOLD RAPID_OFF_COOLDOWN_SECONDS RUNNER_VERSION RUNNER_SHA256 CLOUD_INIT
CONTROLLER_LIBRARY_ONLY=1 source "$ROOT/ci/controller.sh"

# The clock stands still, so ages land exactly on their limits.
TEST_NOW=$(date +%s)
date() { if [[ $* == +%s ]]; then echo "$TEST_NOW"; else command date "$@"; fi; }
ago() { date -u -d "@$((TEST_NOW - $1))" +%FT%TZ; }

# Calls are recorded to a file: the controller invokes the API functions
# inside command substitutions, and a subshell cannot append to an array.
CALLS_FILE="$TEST_DIR/calls"
# MAX_AGE_MINUTES in both ci/controller.sh and controller.env.example must stay
# above the longest workflow timeout-minutes on non-hosted (self-hosted builder)
# jobs, with headroom for each file's MAX_BOOT_MINUTES plus cloud-init,
# registration, upload/teardown, and the controller tick interval.
INVARIANT_OUT=$(python3 - "$ROOT" "$MAX_AGE_MINUTES" "$MAX_BOOT_MINUTES" <<'PY'
import glob
import os
import re
import sys
import yaml

root, script_max_age, script_max_boot = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
env_example_path = os.path.join(root, "ci", "controller-box", "controller.env.example")

with open(env_example_path, encoding="utf-8") as f:
    env_src = f.read()
m_env_age = re.search(r"^MAX_AGE_MINUTES=(\d+)$", env_src, re.M)
m_env_boot = re.search(r"^MAX_BOOT_MINUTES=(\d+)$", env_src, re.M)
if not m_env_age or not m_env_boot:
    sys.exit("FAIL: could not parse MAX_AGE_MINUTES / MAX_BOOT_MINUTES in ci/controller-box/controller.env.example")
env_max_age, env_max_boot = int(m_env_age.group(1)), int(m_env_boot.group(1))

# Fail-closed: skip only jobs statically restricted to known hosted runners
# (or local reusable workflows scanned in the same pass); every self-hosted,
# custom, or dynamic runner job is checked against MAX_AGE_MINUTES.
HOSTED_RUNNERS = {
    "ubuntu-latest",
    "ubuntu-24.04",
    "ubuntu-24.04-arm",
    "namespace-profile-arm64-linux-apple-12x32",
    "namespace-profile-linux-amd64-4x16",
    "namespace-profile-untrusted-amd64-4x16",
}

def is_hosted_label(val):
    return isinstance(val, str) and val.strip().lower() in HOSTED_RUNNERS

def is_hosted_only(job):
    runs_on = job.get("runs-on")
    if runs_on is None:
        uses = job.get("uses")
        return isinstance(uses, str) and uses.startswith("./.github/workflows/")
    if is_hosted_label(runs_on):
        return True
    if isinstance(runs_on, str):
        m = re.fullmatch(r"\s*\$\{\{.*?&&\s*'([^']+)'\s*\|\|\s*'([^']+)'\s*\}\}\s*", runs_on)
        if m and is_hosted_label(m.group(1)) and is_hosted_label(m.group(2)):
            return True
    if isinstance(runs_on, str) and re.fullmatch(r"\s*\$\{\{\s*matrix\.runner\s*\}\}\s*", runs_on):
        matrix = (job.get("strategy") or {}).get("matrix")
        if isinstance(matrix, dict) and not isinstance(matrix.get("include"), str):
            runners = []
            if "runner" in matrix:
                r = matrix["runner"]
                runners.extend(r if isinstance(r, list) else [r])
            for item in matrix.get("include") or []:
                if not isinstance(item, dict):
                    return False
                if "runner" in item:
                    runners.append(item["runner"])
                elif "runner" not in matrix:
                    return False
            return bool(runners) and all(is_hosted_label(r) for r in runners)
    return False

for name, sample, want_hosted in (
    ("static hosted", {"runs-on": "ubuntu-24.04"}, True),
    ("local reusable workflow", {"uses": "./.github/workflows/package-prs.yml"}, True),
    ("external reusable workflow", {"uses": "org/repo/.github/workflows/ci.yml@main"}, False),
    ("static hosted matrix", {"runs-on": "${{ matrix.runner }}", "strategy": {"matrix": {"include": [{"runner": "ubuntu-24.04"}, {"runner": "ubuntu-24.04-arm"}]}}}, True),
    ("mixed static hosted and builder matrix", {"runs-on": "${{ matrix.runner }}", "strategy": {"matrix": {"runner": ["ubuntu-24.04", "omarchy-builder"]}}}, False),
    ("hosted-looking custom label", {"runs-on": "ubuntu-custom-builder"}, False),
    ("static builder", {"runs-on": ["self-hosted", "omarchy-builder"]}, False),
    ("dynamic matrix builder", {"runs-on": "${{ fromJSON(matrix.runner) }}", "strategy": {"matrix": "${{ fromJson(needs.changes.outputs.rebuild) }}"}}, False),
    ("dynamic matrix include", {"runs-on": "${{ matrix.runner }}", "strategy": {"matrix": {"runner": ["ubuntu-24.04"], "include": "${{ fromJSON(inputs.extra) }}"}}}, False),
    ("hosted ternary expression", {"runs-on": "${{ github.event_name != 'pull_request' && 'namespace-profile-linux-amd64-4x16' || 'namespace-profile-untrusted-amd64-4x16' }}"}, True),
    ("mixed ternary expression", {"runs-on": "${{ github.event_name != 'pull_request' && 'namespace-profile-linux-amd64-4x16' || 'omarchy-builder' }}"}, False),
    ("non-hosted expression", {"runs-on": "${{ matrix.arch == 'aarch64' && 'ubuntu-24.04-arm' || fromJSON('[\"self-hosted\",\"omarchy-builder\"]') }}"}, False),
):
    if is_hosted_only(sample) != want_hosted:
        sys.exit(f"FAIL: runner check {name!r}: expected hosted_only={want_hosted}")

builder_jobs = []
errors = []
for path in sorted(glob.glob(os.path.join(root, ".github", "workflows", "*.y*ml"))):
    with open(path, encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    wf = os.path.basename(path)
    for job_id, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict) or is_hosted_only(job):
            continue
        timeout = job.get("timeout-minutes")
        if type(timeout) is not int or timeout <= 0:
            errors.append(
                f"{wf}:{job_id} runs on non-hosted runners without a positive integer timeout-minutes (got {timeout!r})"
            )
        else:
            builder_jobs.append((wf, job_id, timeout))

found_jobs = {(wf, job_id) for wf, job_id, _ in builder_jobs}
missing_jobs = sorted({("build-pr.yml", "build"), ("publish.yml", "rebuild")} - found_jobs)
if missing_jobs:
    sys.exit(f"FAIL: workflow scan missed expected builder jobs: {missing_jobs}")
if ("release-rc.yml", "build") in found_jobs:
    sys.exit("FAIL: release-rc.yml:build must run on hosted runners, not self-hosted droplets")

max_wf, max_job, max_timeout = max(builder_jobs, key=lambda x: x[2])
# Margin above timeout + MAX_BOOT_MINUTES for cloud-init, runner registration,
# artifact upload/teardown, and the 1-minute controller tick interval.
margin = 15

for label, age, boot in (
    ("ci/controller.sh", script_max_age, script_max_boot),
    ("ci/controller-box/controller.env.example", env_max_age, env_max_boot),
):
    min_required = max_timeout + boot + margin
    if age < min_required:
        errors.append(
            f"{label} MAX_AGE_MINUTES={age} < {min_required} "
            f"(max builder timeout {max_timeout}m in {max_wf}:{max_job} + {boot}m boot + {margin}m margin)"
        )

if errors:
    for err in errors:
        print(f"FAIL: {err}", file=sys.stderr)
    sys.exit(1)

print(
    f"{max_timeout}\tPASS: MAX_AGE_MINUTES (script={script_max_age}m, env={env_max_age}m) stays above "
    f"{max_timeout}m ({max_wf}:{max_job}) + MAX_BOOT_MINUTES + {margin}m across {len(builder_jobs)} builder jobs"
)
PY
)
MAX_WORKFLOW_TIMEOUT=${INVARIANT_OUT%%$'\t'*}
echo "${INVARIANT_OUT#*$'\t'}"

NOW=$(ago 0)
AT_JOB_WITH_BOOT=$(ago $(((MAX_WORKFLOW_TIMEOUT + MAX_BOOT_MINUTES) * 60)))
AT_MAX_AGE=$(ago $((MAX_AGE_MINUTES * 60)))
OLD=$(ago $((MAX_AGE_MINUTES * 60 + 1)))
STUCK=$(ago $(((MAX_BOOT_MINUTES + 5) * 60)))

# Scenario state: DROPLETS is "id status created" lines, QUEUED a count,
# BUSY a count.
do_api() {
  local path=$1; shift
  echo "do $path $*" >>"$CALLS_FILE"
  case "$path" in
    sizes\?*) echo '{"sizes":[{"slug":"g5-32vcpu-64gb-50gb","available":true,"regions":["ric1"]}]}' ;;
    droplets\?*) printf '%s\n' "$DROPLETS" | jq -Rs '{droplets: [split("\n")[] | select(length>0) | split(" ") | {id: .[0]|tonumber, status: .[1], created_at: .[2]}]}' ;;
    droplets) cat >/dev/null; echo '{"droplet":{"id":999}}' ;;
    droplets/*) echo '{}' ;;
  esac
}
gh_api() {
  local path=$1; shift
  echo "gh $path $*" >>"$CALLS_FILE"
  case "$path" in
    */actions/runs\?status=in_progress*) echo '{"workflow_runs":[]}' ;;
    */actions/runs\?*) jq -nc --argjson n "$QUEUED" '{workflow_runs: [range($n) | {id: .}]}' ;;
    */actions/runs/*/jobs\?*) echo '{"jobs":[{"id":'"$(echo "$path" | cut -d/ -f6)"',"status":"queued","labels":["self-hosted","omarchy-builder"]}]}' ;;
    */actions/runners\?*) jq -nc --argjson n "$BUSY" '{runners: [range($n) | {busy: true, labels: [{name: "omarchy-builder"}]}]}' ;;
    */generate-jitconfig) echo '{"runner":{"id":42},"encoded_jit_config":"SklUQ0ZH"}' ;;
    */actions/runners/*) echo '' ;;
    *) echo "Unexpected GitHub API request: $path" >&2; return 1 ;;
  esac
}

creates() { grep -c '^do droplets -X POST' "$CALLS_FILE" || true; }
deletes() { grep -c '^do droplets/.* -X DELETE' "$CALLS_FILE" || true; }
run() { # run [expected status]
  local rc=0; : >"$CALLS_FILE"; controller_tick >/dev/null 2>&1 || rc=$?
  [[ $rc == "${1:-0}" ]] || { echo "FAIL: tick exited $rc, want ${1:-0}"; cat "$CALLS_FILE"; exit 1; }
}
check() { # check <name> <expected creates> <expected deletes>
  local c d; c=$(creates); d=$(deletes)
  if [[ "$c" == "$2" && "$d" == "$3" ]]; then echo "PASS: $1"; else echo "FAIL: $1 (creates=$c want $2, deletes=$d want $3)"; cat "$CALLS_FILE"; exit 1; fi
}

DROPLETS="" QUEUED=0 BUSY=0; run; check "idle: nothing queued, nothing to reap" 0 0
DROPLETS="" QUEUED=2 BUSY=0; run; check "two queued, none live: create two" 2 0
DROPLETS="1 active $NOW" QUEUED=1 BUSY=1; run; check "one queued, one live but busy: create one" 1 0
DROPLETS="1 active $NOW" QUEUED=1 BUSY=0; run; check "one queued, one live and idle: it will take it" 0 0
DROPLETS="1 off $NOW" QUEUED=0 BUSY=0; run; check "powered-off droplet reaped" 0 1
DROPLETS="1 active $AT_JOB_WITH_BOOT" QUEUED=0 BUSY=0; run; check "active droplet at workflow timeout plus boot (${MAX_WORKFLOW_TIMEOUT}m + ${MAX_BOOT_MINUTES}m) is not reaped" 0 0
DROPLETS="1 active $AT_MAX_AGE" QUEUED=0 BUSY=0; run; check "active droplet at MAX_AGE_MINUTES (${MAX_AGE_MINUTES}m) boundary is not reaped" 0 0
DROPLETS="1 active $OLD" QUEUED=0 BUSY=0; run; check "droplet 1s over MAX_AGE_MINUTES reaped even if active" 0 1
DROPLETS="1 new $STUCK" QUEUED=1 BUSY=0; run; check "droplet stuck provisioning reaped and replaced" 1 1
DROPLETS="1 new $NOW" QUEUED=1 BUSY=0; run; check "droplet still provisioning is left to boot" 0 0
DROPLETS=$'1 active '"$NOW"$'\n2 active '"$NOW"$'\n3 active '"$NOW"$'\n4 active '"$NOW" QUEUED=3 BUSY=4; MAX_DROPLETS=4; run; check "at cap: no creates" 0 0
DROPLETS=$'1 active '"$NOW"$'\n2 active '"$NOW" QUEUED=5 BUSY=2; MAX_DROPLETS=3; run; check "cap limits creates to remaining room" 1 0
DROPLETS="1 off $NOW" QUEUED=1 BUSY=0; MAX_DROPLETS=4; run; check "off droplet is not capacity: reaped and replaced" 1 1

# The large pool. A droplet line may carry a fourth field, its tags besides
# omarchy-builder; queued jobs and busy runners are given per label.
do_api() {
  local path=$1; shift
  echo "do $path $*" >>"$CALLS_FILE"
  case "$path" in
    sizes\?*) echo '{"sizes":[{"slug":"g5-32vcpu-64gb-50gb","available":true,"regions":["ric1"]},{"slug":"g5-64vcpu-128gb-80gb","available":true,"regions":["ric1"]}]}' ;;
    droplets\?*) printf '%s\n' "$DROPLETS" | jq -Rs '{droplets: [split("\n")[] | select(length>0) | split(" ") | {id: .[0]|tonumber, status: .[1], created_at: .[2], tags: (["omarchy-builder"] + (.[3] // "" | split(",") | map(select(length>0))))}]}' ;;
    droplets)
      jq -c . >>"$CALLS_FILE"
      [[ ${POST_RC:-0} == 0 ]] || {
        if [[ -n ${POST_ERR_BODY:-} ]]; then
          printf '%s\n' "$POST_ERR_BODY"
        elif [[ $POST_RC == 22 ]]; then
          printf '%s\n' '{"id":"server_error"}'
        fi
        return "$POST_RC"
      }
      echo '{"droplet":{"id":999}}' ;;
    droplets/*)
      [[ " ${DELETE_FAIL:-} " != *" ${path#droplets/} "* ]] || { echo '{"id":"server_error","message":"boom"}'; return 22; }
      [[ " ${DELETE_GONE:-} " != *" ${path#droplets/} "* ]] || { echo '{"id":"not_found"}'; return 22; }
      echo '{}' ;;
  esac
}
gh_api() {
  local path=$1; shift
  echo "gh $path $*" >>"$CALLS_FILE"
  case "$path" in
    */actions/runs\?status=in_progress*) echo '{"workflow_runs":[]}' ;;
    */actions/runs\?*) echo '{"workflow_runs":[{"id":1}]}' ;;
    */actions/runs/*/jobs\?*) jq -nc --argjson d "$QUEUED" --argjson l "$QUEUED_LARGE" '{jobs: ([range($d) | {id: ., status: "queued", labels: ["self-hosted","omarchy-builder"]}] + [range($l) | {id: (. + 100), status: "queued", labels: ["self-hosted","omarchy-builder-large"]}])}' ;;
    */actions/runners\?*) jq -nc --argjson d "$BUSY" --argjson l "$BUSY_LARGE" '{runners: ([range($d) | {busy: true, labels: [{name: "omarchy-builder"}]}] + [range($l) | {busy: true, labels: [{name: "omarchy-builder-large"}]}])}' ;;
    */generate-jitconfig)
      jq -c . <<<"${*: -1}" >>"$CALLS_FILE"
      [[ -z ${JIT_API_FAIL:-} ]] || return 22
      [[ ${NO_JIT_CONFIG:-} ]] && echo '{}' || echo '{"runner":{"id":77},"encoded_jit_config":"SklUTEFS"}' ;;
    */actions/runners/*) echo '' ;;
    *) echo "Unexpected GitHub API request: $path" >&2; return 1 ;;
  esac
}
large_creates() { grep -c '"size":"g5-64vcpu-128gb-80gb"' "$CALLS_FILE" || true; }
check_large() { # check_large <name> <expected creates> <expected large creates>
  local c l; c=$(creates); l=$(large_creates)
  if [[ "$c" == "$2" && "$l" == "$3" ]]; then echo "PASS: $1"; else echo "FAIL: $1 (creates=$c want $2, large=$l want $3)"; cat "$CALLS_FILE"; exit 1; fi
}
MAX_DROPLETS=6 BUSY=0 BUSY_LARGE=0
DROPLETS="" QUEUED=0 QUEUED_LARGE=1; run; check_large "a large job gets one large droplet" 1 1
large_droplet_name=$(grep -F '"size":"g5-64vcpu-128gb-80gb"' "$CALLS_FILE" | jq -r .name)
grep -F '"size":"g5-64vcpu-128gb-80gb"' "$CALLS_FILE" | jq -e '.tags == ["omarchy-builder","omarchy-builder-large"] and (.user_data | contains("SklUTEFS"))' >/dev/null \
  && grep '^{".*"runner_group_id":1' "$CALLS_FILE" | jq -e --arg name "$large_droplet_name" '
       .name == $name
       and .runner_group_id == 1
       and .labels == ["self-hosted","linux","x64","omarchy-builder-large"]
       and .work_folder == "_work"
     ' >/dev/null \
  && echo "PASS: a large droplet carries both tags and requests large-pool JIT config" \
  || { echo "FAIL: large create body or JIT payload"; cat "$CALLS_FILE"; exit 1; }
DROPLETS="1 active $NOW omarchy-builder-large" QUEUED=1 QUEUED_LARGE=0; run; check_large "an idle large droplet does not absorb an ordinary job" 1 0
DROPLETS="1 active $NOW" QUEUED=0 QUEUED_LARGE=1; run; check_large "an idle ordinary droplet does not absorb a large job" 1 1
DROPLETS="1 active $NOW omarchy-builder-large" QUEUED=0 QUEUED_LARGE=1; run; check_large "an idle large droplet takes the large job" 0 0
DROPLETS="1 active $NOW" QUEUED=2 QUEUED_LARGE=2 BUSY=1 MAX_DROPLETS=2; run; check_large "each pool has its own cap: one ordinary and one large" 2 1
DROPLETS=$'1 active '"$NOW"$'\n2 active '"$NOW" QUEUED=0 QUEUED_LARGE=1 BUSY=0 MAX_DROPLETS=2; run; check_large "idle ordinary droplets at their cap do not hold back chromium" 1 1
DROPLETS="1 active $NOW omarchy-builder-large" QUEUED=1 QUEUED_LARGE=1 BUSY_LARGE=1 MAX_DROPLETS=6; run; check_large "a busy large builder at its cap leaves ordinary jobs alone" 1 0
BUSY_LARGE=0
DROPLETS="" QUEUED=1 QUEUED_LARGE=1 BUSY=0 MAX_DROPLETS=6; run
[[ $(grep -c 'runs?status=queued' "$CALLS_FILE") == 1 ]] && echo "PASS: one queue scan per tick serves both pools" \
  || { echo "FAIL: queue scanned more than once"; grep 'runs?status' "$CALLS_FILE"; exit 1; }
DROPLETS="1 active $NOW ops" QUEUED=1 QUEUED_LARGE=0; run; check_large "an operator tag keeps a droplet in the default pool" 0 0
DROPLETS="1 active $NOW ops,omarchy-builder-large" QUEUED=0 QUEUED_LARGE=1; run; check_large "a large droplet with an operator tag stays large" 0 0
: >"$CALLS_FILE"; DROPLETS="" QUEUED=1 QUEUED_LARGE=1
if NO_JIT_CONFIG=1 controller_tick >/dev/null; then echo "FAIL: a missing JIT config passed the tick"; exit 1; fi
check_large "no JIT config: no droplet, and the tick fails" 0 0
: >"$CALLS_FILE"
if JIT_API_FAIL=1 controller_tick >/dev/null; then echo "FAIL: a failed generate-jitconfig call passed the tick"; exit 1; fi
check_large "generate-jitconfig API failure: no droplet, and the tick fails" 0 0
: >"$CALLS_FILE"
if BUNDLED_CLOUD_INIT=/nonexistent controller_tick >/dev/null 2>&1; then echo "FAIL: an unreadable cloud-init passed the tick"; exit 1; fi
if grep -q '^gh .*/generate-jitconfig' "$CALLS_FILE"; then echo "FAIL: unreadable cloud-init requested a JIT config"; cat "$CALLS_FILE"; exit 1; fi
check_large "unreadable cloud-init: no droplet, no JIT config request, and the tick fails" 0 0
: >"$CALLS_FILE"
if LARGE_SIZES=sold-out controller_tick >/dev/null; then echo "FAIL: a refused large pool passed the tick"; exit 1; fi
check_large "a refused large pool still lets the default pool create, and the tick fails" 1 0
[[ $(grep -c '^gh .*/generate-jitconfig' "$CALLS_FILE") == 1 ]] \
  && echo "PASS: a sold-out pool skips generate-jitconfig" \
  || { echo "FAIL: sold-out pool called generate-jitconfig"; cat "$CALLS_FILE"; exit 1; }
DROPLETS="" QUEUED=1 QUEUED_LARGE=1; run
[[ $(grep '^{"name".*"size"' "$CALLS_FILE" | jq -r .size | paste -sd' ') == "g5-32vcpu-64gb-50gb g5-64vcpu-128gb-80gb" ]] \
  && echo "PASS: the default pool creates before the large pool" \
  || { echo "FAIL: pool order"; grep '^{"name".*"size"' "$CALLS_FILE" | jq -r .size; exit 1; }

BOOT=$((MAX_BOOT_MINUTES * 60)) MAX_DROPLETS=2 QUEUED_LARGE=0
DROPLETS=$'1 off '"$NOW"$'\n2 off '"$NOW" QUEUED=1 DELETE_FAIL=1; run 1
check "a failed DELETE does not stop the others, and the job gets a new droplet" 1 2
DROPLETS=$'1 off '"$NOW"$'\n2 active '"$NOW" QUEUED=2; run 1
check "the droplet left behind holds its slot under the cap" 0 1
DROPLETS=$'1 active '"$OLD"$'\n2 active '"$NOW" QUEUED=1 BUSY=1 MAX_DROPLETS=3; run 1
check "an over-age builder that failed to delete still counts its busy runner" 0 1
BUSY=0 MAX_DROPLETS=2
DROPLETS="1 off $NOW" QUEUED=1 DELETE_FAIL="" DELETE_GONE=1; run
check "a droplet already gone counts as deleted and is replaced" 1 1
DELETE_GONE=""
DROPLETS="1 new $(ago "$BOOT")"; run; check "a droplet provisioning for exactly MAX_BOOT_MINUTES is left to boot" 0 0
DROPLETS="1 new $(ago $((BOOT + 1)))"; run; check "a droplet provisioning 1s past MAX_BOOT_MINUTES is replaced" 1 1
DROPLETS="1 active garbage"; run 1; check "an unreadable timestamp fails the tick" 0 0
grep -q '^gh' "$CALLS_FILE" && { echo "FAIL: an unreadable timestamp still scanned the queue"; exit 1; }
# A create that times out (even if a JSON body arrived before abort) or gets a
# 5xx may have started a droplet: neither retries another size nor deletes the
# JIT runner registration.
for POST_RC in 28 22; do
  POST_ERR_BODY=""
  DROPLETS="" QUEUED=2; SIZES="g5-32vcpu-64gb-50gb g5-64vcpu-128gb-80gb" run 1
  check "a create failing with curl exit $POST_RC is not retried with another size" 1 0
  if grep -q '^gh repos/o/r/actions/runners/77 -X DELETE' "$CALLS_FILE"; then
    echo "FAIL: ambiguous create error $POST_RC deleted runner 77"; cat "$CALLS_FILE"; exit 1
  fi
done
for partial_body in '{"id":"unprocessable_entity"}' '{"id":"forbidden"}'; do
  POST_RC=28 POST_ERR_BODY=$partial_body
  DROPLETS="" QUEUED=1; SIZES="g5-32vcpu-64gb-50gb g5-64vcpu-128gb-80gb" run 1
  check "a curl timeout with partial JSON ($partial_body) does not retry" 1 0
  if grep -q '^gh repos/o/r/actions/runners/77 -X DELETE' "$CALLS_FILE"; then
    echo "FAIL: curl timeout with partial JSON deleted runner 77"; cat "$CALLS_FILE"; exit 1
  fi
done
echo "PASS: ambiguous create failure leaves JIT runner registration intact"
# Definite 4xx HTTP refusals (curl exit 22, matched case-insensitively) created
# no droplet, so the unused JIT runner registration is deleted immediately.
for err_body in '{"id":"forbidden","message":"Unable to authenticate you."}' '{"id":"Unauthorized","message":"Unable to authenticate you."}'; do
  POST_RC=22 POST_ERR_BODY=$err_body
  DROPLETS="" QUEUED=1; SIZES="g5-32vcpu-64gb-50gb g5-64vcpu-128gb-80gb" run 1
  check "a definite 4xx create refusal ($err_body) is not retried with another size" 1 0
  grep -q '^gh repos/o/r/actions/runners/77 -X DELETE' "$CALLS_FILE" \
    || { echo "FAIL: definite 4xx create refusal left runner 77 behind"; cat "$CALLS_FILE"; exit 1; }
done
echo "PASS: definite 4xx create refusals delete unused JIT runner registration"
POST_RC=0 POST_ERR_BODY="" MAX_DROPLETS=6

# A large in-progress matrix has no waiting jobs on page one. The queued
# workflow is on page two of the run listing; the same run can appear in
# both status queries while GitHub updates it, so count its jobs once.
gh_api() {
  case "$1" in
    *runs?status=queued*page=1) jq -nc '{workflow_runs: [range(100) | {id: .}]}' ;;
    *runs?status=queued*page=2) echo '{"workflow_runs":[{"id":999}]}' ;;
    *runs?status=in_progress*) echo '{"workflow_runs":[{"id":999},{"id":1000}]}' ;;
    *runs/999/jobs*page=1) jq -nc '{jobs: [range(100) | {id: .,status:"completed",labels:["omarchy-builder"]}]}' ;;
    *runs/999/jobs*page=2) echo '{"jobs":[{"id":9991,"status":"queued","labels":["omarchy-builder"]}]}' ;;
    *runs/1000/jobs*) echo '{"jobs":[{"id":10001,"status":"queued","labels":["omarchy-builder"]},{"id":10002,"status":"queued","labels":["ubuntu-latest"]},{"id":10003,"status":"in_progress","labels":["omarchy-builder"]}]}' ;;
    *jobs*) echo '{"jobs":[]}' ;;
    *) echo "Unexpected API request: $1" >&2; return 1 ;;
  esac
}
[[ $(queued_jobs) == 2 ]] || { echo "FAIL: full queue across pages and workflow states"; exit 1; }
echo "PASS: later run/job pages and in-progress workflows count each waiting builder once"

gh_api() {
  case "$1" in
    *runs?status=queued*) echo '{"workflow_runs":[{"id":1}]}' ;;
    *runs?status=in_progress*) echo '{"workflow_runs":[]}' ;;
    *jobs*page=1) jq -nc '{jobs:[range(100)|{id:.,status:"completed",labels:[]}]}' ;;
    *) return 1 ;;
  esac
}
if queued_jobs >/dev/null; then echo "FAIL: a failed later page looks like an empty queue"; exit 1; fi
echo "PASS: API failures stop the queue query"

# Later pages of droplets and runners count. A failed droplet list fails the
# tick before the queue scan; it no longer hides behind a process substitution.
do_api() {
  echo "do $*" >>"$CALLS_FILE"
  case "$1" in
    droplets\?*page=1) [[ -z ${LIST_FAILS:-} ]] || return 22; jq -nc --arg t "$NOW" '{droplets: [range(1; 201) | {id: ., status: "active", created_at: $t}]}' ;;
    droplets\?*page=2) jq -nc --arg t "$NOW" '{droplets: [{id: 201, status: "off", created_at: $t}]}' ;;
    *) echo '{}' ;;
  esac
}
gh_api() {
  echo "gh $1" >>"$CALLS_FILE"
  case "$1" in
    */actions/runners\?*page=1) jq -nc '{runners: [range(100) | {busy: false, labels: []}]}' ;;
    */actions/runners\?*page=2) echo '{"runners":[{"busy":true,"labels":[{"name":"omarchy-builder"}]}]}' ;;
    *) echo '{"workflow_runs":[]}' ;;
  esac
}
run; grep -q '^do droplets/201 -X DELETE' "$CALLS_FILE" && [[ $(busy_runners) == 1 ]] \
  && echo "PASS: droplets and runners on second pages count" \
  || { echo "FAIL: second pages"; cat "$CALLS_FILE"; exit 1; }
LIST_FAILS=1; run 1; check "a failed droplet list fails the tick" 0 0
grep -q '^gh' "$CALLS_FILE" && { echo "FAIL: a failed droplet list still scanned the queue"; exit 1; }

# The create body must carry the tag (reaper scope), default-pool JIT config,
# and substituted user-data, streamed via stdin (--data-binary @-). Use a valid
# >4096-byte standard base64 fixture with + / = (length 4208 = 1052 * 4).
BODY_FILE="$TEST_DIR/body"
JIT_REQ_FILE="$TEST_DIR/jit-req"
DO_ARGS_FILE="$TEST_DIR/do-args"
LONG_JIT=$(printf 'Ab+/' ; printf '%*s' 4202 '' | tr ' ' 'Q' ; printf '==')
do_api() {
  local path=$1; shift
  case "$path" in
    droplets)
      printf '%s\n' "$*" >"$DO_ARGS_FILE"
      cat >"$BODY_FILE"
      echo '{"droplet":{"id":1}}' ;;
    sizes*) echo '{"sizes":[{"slug":"g5-32vcpu-64gb-50gb","available":true,"regions":["ric1"]}]}' ;;
    *) echo '{"droplets":[]}' ;;
  esac
}
gh_api() {
  local path=$1; shift
  case "$path" in
    repos/o/r/actions/runners/generate-jitconfig)
      [[ " $* " == *" -X POST "* && " $* " == *" Content-Type: application/json "* ]] || return 1
      printf '%s' "${*: -1}" >"$JIT_REQ_FILE"
      jq -nc --arg jit "$LONG_JIT" '{runner:{id:55}, encoded_jit_config:$jit}' ;;
    *) return 1 ;;
  esac
}
CANDIDATES=""; create_droplet >/dev/null
droplet_name=$(jq -r .name "$BODY_FILE")
[[ $(<"$DO_ARGS_FILE") == "-X POST --data-binary @-" ]] \
  && jq -e --arg name "$droplet_name" '
       .name == $name
       and .runner_group_id == 1
       and .labels == ["self-hosted","linux","x64","omarchy-builder"]
       and .work_folder == "_work"
     ' "$JIT_REQ_FILE" >/dev/null \
  && jq -e --arg jit "$LONG_JIT" '.tags == ["omarchy-builder"] and .size == "g5-32vcpu-64gb-50gb" and (.user_data | contains($jit)) and (.user_data | test("__") | not)' "$BODY_FILE" >/dev/null \
  && echo "PASS: create body carries tag, size, default-pool JIT request, stdin body, and substituted user-data" \
  || { echo "FAIL: create body or JIT request"; cat "$DO_ARGS_FILE"; jq . "$JIT_REQ_FILE"; jq . "$BODY_FILE" | head -20; exit 1; }

# Reject invalid standard base64 or multi-line encoded_jit_config values before
# creating a droplet, cleaning up any runner ID returned alongside the unusable config.
for bad_jit in \
  '{}' \
  '{"runner":{"id":66},"encoded_jit_config":""}' \
  '{"runner":{"id":66},"encoded_jit_config":"AAAA\nBBB"}' \
  '{"runner":{"id":66},"encoded_jit_config":"QUJ\n"}' \
  '{"runner":{"id":66},"encoded_jit_config":"A-B_"}' \
  '{"runner":{"id":66},"encoded_jit_config":"QUJ"}' \
  '{"runner":{"id":66},"encoded_jit_config":"A==="}' \
  '{"runner":{"id":66},"encoded_jit_config":"QUJ "}'; do
  : >"$BODY_FILE"; : >"$CALLS_FILE"
  gh_api() {
    echo "gh $*" >>"$CALLS_FILE"
    case "$1" in
      */generate-jitconfig) printf '%s\n' "$bad_jit" ;;
      */actions/runners/66) echo '' ;;
      *) return 1 ;;
    esac
  }
  if CANDIDATES=""; create_droplet >/dev/null 2>&1 || [[ -s $BODY_FILE ]]; then
    echo "FAIL: malformed JIT config response '$bad_jit' created a droplet"; exit 1
  fi
  if [[ $bad_jit == *'"id":66'* ]] && ! grep -q '^gh repos/o/r/actions/runners/66 -X DELETE' "$CALLS_FILE"; then
    echo "FAIL: malformed JIT config with runner id 66 skipped cleanup"; cat "$CALLS_FILE"; exit 1
  fi
done
echo "PASS: invalid base64 or multi-line encoded_jit_config creates no droplet and cleans up any runner id"

gh_api() { jq -nc --arg jit "$LONG_JIT" '{runner:{id:55}, encoded_jit_config:$jit}'; }

# Account keys reach the create, so DigitalOcean emails no root password.
CANDIDATES=""; DO_SSH_KEYS='[123]' create_droplet >/dev/null
jq -e '.ssh_keys == [123]' "$BODY_FILE" >/dev/null \
  && echo "PASS: create body attaches DO_SSH_KEYS" \
  || { echo "FAIL: create body ssh_keys"; jq .ssh_keys "$BODY_FILE"; exit 1; }

# Exercise the controller-rendered cloud-init bootstrap offline against valid,
# tampered, extraction-failing, and unsupported-architecture runs.
"$ROOT/tests/runner-tarball-sha256.py" "$BODY_FILE"

# Obsolete RUNNER_VERSION, RUNNER_SHA256, and CLOUD_INIT env overrides warn and
# still provision with the bundled template so rollout never stalls.
CUSTOM_CLOUD_INIT="$TEST_DIR/cloud-init"
printf '# CUSTOM_CLOUD_INIT_SENTINEL\n' >"$CUSTOM_CLOUD_INIT"
for env_case in "RUNNER_VERSION=0.0.0-obsolete" "RUNNER_SHA256=deadbeef" "CLOUD_INIT=$CUSTOM_CLOUD_INIT"; do
  : >"$BODY_FILE"
  out=$(export "${env_case?}"; CANDIDATES=""; create_droplet 2>&1)
  want_warn="ignoring RUNNER_VERSION/RUNNER_SHA256 from environment"
  sentinel=${env_case#*=}
  if [[ $env_case == CLOUD_INIT=* ]]; then
    want_warn="ignoring CLOUD_INIT ($CUSTOM_CLOUD_INIT) from environment"
    sentinel="CUSTOM_CLOUD_INIT_SENTINEL"
  fi
  if [[ $out != *"$want_warn"* ]] ||
     ! jq -e --arg bad "$sentinel" '
       (.user_data | contains("sha256sum --check --strict"))
       and (.user_data | contains($bad) | not)
     ' "$BODY_FILE" >/dev/null; then
    echo "FAIL: env override $env_case (out=$out)"; exit 1
  fi
done
echo "PASS: obsolete RUNNER_VERSION, RUNNER_SHA256, and CLOUD_INIT env vars warn and use bundled template"

# SSH keys reach user-data literally; malformed SSH_KEYS_JSON or DO_SSH_KEYS is
# refused before a JIT config is requested.
keys='["ssh-ed25519 AAAA a&b|c\\1 $HOME"]'
CANDIDATES=""; SSH_KEYS_JSON=$keys create_droplet >/dev/null
jq -e --arg keys "$keys" '.user_data | contains("ssh_authorized_keys: \($keys)\n")' "$BODY_FILE" >/dev/null \
  && echo "PASS: &, |, backslash and \$ in SSH_KEYS_JSON reach user-data unchanged" \
  || { echo "FAIL: SSH keys in user-data"; jq -r .user_data "$BODY_FILE" | grep ssh_authorized_keys; exit 1; }
gh_api() { echo asked >>"$CALLS_FILE"; echo '{"runner":{"id":55},"encoded_jit_config":"SklUVE9L"}'; }
for bad in 'not-json' '[1]' '["a"] ["b"]'; do
  : >"$CALLS_FILE"; CANDIDATES=""
  if SSH_KEYS_JSON=$bad create_droplet >/dev/null 2>&1 || [[ -s $CALLS_FILE ]]; then
    echo "FAIL: SSH_KEYS_JSON '$bad' was used"; exit 1
  fi
done
echo "PASS: SSH_KEYS_JSON that is not one array of strings creates nothing and asks for no JIT config"
for bad_do in 'not-json' '{}' '[] []'; do
  : >"$CALLS_FILE"; CANDIDATES=""
  if DO_SSH_KEYS=$bad_do create_droplet >/dev/null 2>&1 || [[ -s $CALLS_FILE ]]; then
    echo "FAIL: DO_SSH_KEYS '$bad_do' was used"; exit 1
  fi
done
echo "PASS: DO_SSH_KEYS that is not one JSON array creates nothing and asks for no JIT config"

# Sizes are tried in SIZES order, each in the regions DigitalOcean lists it
# in stock (REGIONS first); a 422 falls through to the next pair with the
# refusal's message logged, and a refused pair is not retried in the tick.
# When every pair is refused, the create fails and removes the unused JIT runner.
do_api() {
  case "$1" in
    sizes*) echo '{"sizes":[
      {"slug":"small","available":true,"regions":["r1","r2"]},
      {"slug":"gone","available":false,"regions":["r1"]},
      {"slug":"big","available":true,"regions":["r3"]}]}' ;;
    droplets)
      local pair; pair=$(jq -r '"\(.size)@\(.region)"'); echo "$pair" >>"$CALLS_FILE"
      [[ $pair == big@r3 ]] && { echo '{"droplet":{"id":2}}'; return 0; }
      echo '{"id":"unprocessable_entity","message":"Size is not available in this region."}'; return 22 ;;
  esac
}
gh_api() {
  local path=$1; shift
  echo "gh $path $*" >>"$CALLS_FILE"
  case "$path" in
    */generate-jitconfig) echo '{"runner":{"id":88},"encoded_jit_config":"SklUVE9L"}' ;;
    */actions/runners/88) [[ -z ${CLEANUP_FAIL:-} ]] || return 22; echo '' ;;
    *) return 1 ;;
  esac
}
: >"$CALLS_FILE"; CANDIDATES=""
out=$(SIZES="small gone big" REGIONS="r2"; create_droplet; create_droplet)
[[ $(grep -v '^gh ' "$CALLS_FILE" | paste -sd' ') == "small@r2 small@r1 big@r3 big@r3" \
   && $out == *"small in r2 refused: Size is not available in this region."* && $out == *"created droplet 2"* ]] \
  && echo "PASS: a refused size falls back to the next region, then the next size, logging why" \
  || { echo "FAIL: size and region fallback"; echo "$out"; cat "$CALLS_FILE"; exit 1; }
: >"$CALLS_FILE"; CANDIDATES=""
if out=$(SIZES="small gone" create_droplet); then echo "FAIL: every pair refused looks like a create"; exit 1; fi
[[ $out == *"no size in 'small gone' can be created in any region"* ]] \
  && grep -q '^gh repos/o/r/actions/runners/88 -X DELETE' "$CALLS_FILE" \
  && echo "PASS: every size refused everywhere fails the create and deletes the unused JIT runner" \
  || { echo "FAIL: all-refused message or runner cleanup"; echo "$out"; cat "$CALLS_FILE"; exit 1; }
: >"$CALLS_FILE"; CANDIDATES=""
if out=$(CLEANUP_FAIL=1 SIZES="small gone" create_droplet); then echo "FAIL: failed cleanup passed the create"; exit 1; fi
[[ $out == *"could not delete unused runner 88"* && $out == *"no size in 'small gone' can be created in any region"* ]] \
  && echo "PASS: a failed unused-runner DELETE logs and still returns failure" \
  || { echo "FAIL: cleanup failure logging"; echo "$out"; cat "$CALLS_FILE"; exit 1; }

# Rapid-off circuit breaker: when droplets rapidly power off with zero busy
# runners, stop creating replacements during cooldown while still reaping, and
# self-heal when a runner is busy or cooldown expires.
if [[ $RAPID_OFF_MAX_AGE_MINUTES != 4 || $RAPID_OFF_WINDOW_SECONDS != 1200 || $RAPID_OFF_THRESHOLD != 5 || $RAPID_OFF_COOLDOWN_SECONDS != 900 ]]; then
  echo "FAIL: unexpected rapid-off defaults ($RAPID_OFF_MAX_AGE_MINUTES/$RAPID_OFF_WINDOW_SECONDS/$RAPID_OFF_THRESHOLD/$RAPID_OFF_COOLDOWN_SECONDS)"
  exit 1
fi
if (( (RAPID_OFF_THRESHOLD - 1) * RAPID_OFF_MAX_AGE_MINUTES * 60 > RAPID_OFF_WINDOW_SECONDS )); then
  echo "FAIL: default window cannot trip a single-slot pool at max rapid-off age"
  exit 1
fi
echo "PASS: rapid-off circuit breaker defaults match documented values and cover single-slot pools"

BREAKER_STATE="${LOCK}.breaker"
do_api() {
  local path=$1; shift
  echo "do $path $*" >>"$CALLS_FILE"
  case "$path" in
    sizes\?*) echo '{"sizes":[{"slug":"g5-32vcpu-64gb-50gb","available":true,"regions":["ric1"]},{"slug":"g5-64vcpu-128gb-80gb","available":true,"regions":["ric1"]}]}' ;;
    droplets\?*) printf '%s\n' "$DROPLETS" | jq -Rs '{droplets: [split("\n")[] | select(length>0) | split(" ") | {id: .[0]|tonumber, status: .[1], created_at: .[2]}]}' ;;
    droplets) cat >/dev/null; echo '{"droplet":{"id":999}}' ;;
    droplets/*)
      if [[ " ${DELETE_FAIL:-} " == *" ${path#droplets/} "* ]]; then
        echo '{"id":"server_error"}'
        return 22
      fi
      echo '{}' ;;
  esac
}
gh_api() {
  local path=$1; shift
  echo "gh $path $*" >>"$CALLS_FILE"
  case "$path" in
    */actions/runs\?status=in_progress*) echo '{"workflow_runs":[]}' ;;
    */actions/runs\?*) echo '{"workflow_runs":[{"id":1}]}' ;;
    */actions/runs/*/jobs\?*) jq -nc --argjson d "$QUEUED" --argjson l "$QUEUED_LARGE" '{jobs: ([range($d) | {id: ., status: "queued", labels: ["self-hosted","omarchy-builder"]}] + [range($l) | {id: (. + 100), status: "queued", labels: ["self-hosted","omarchy-builder-large"]}])}' ;;
    */actions/runners\?*) jq -nc --argjson d "$BUSY" --argjson l "$BUSY_LARGE" '{runners: ([range($d) | {busy: true, labels: [{name: "omarchy-builder"}]}] + [range($l) | {busy: true, labels: [{name: "omarchy-builder-large"}]}])}' ;;
    */generate-jitconfig) echo '{"runner":{"id":42},"encoded_jit_config":"SklUQ0ZH"}' ;;
    */actions/runners/*) echo '' ;;
    *) echo "Unexpected GitHub API request: $path" >&2; return 1 ;;
  esac
}
make_off_droplets() { # make_off_droplets <count> <age_seconds>
  local n=$1 age=$2 ts i
  ts=$(ago "$age")
  for (( i = 1; i <= n; i++ )); do
    printf '%s off %s\n' "$i" "$ts"
  done
}
run_logged() { # run_logged <expected_rc>
  local rc=0
  : >"$CALLS_FILE"
  TICK_OUT=$(controller_tick 2>&1) || rc=$?
  if [[ $rc != "$1" ]]; then
    echo "FAIL: tick exited $rc, want $1"
    echo "$TICK_OUT"
    cat "$CALLS_FILE"
    exit 1
  fi
}

MAX_DROPLETS=6 MAX_LARGE_DROPLETS=1
SIZES="g5-32vcpu-64gb-50gb" LARGE_SIZES="g5-64vcpu-128gb-80gb" REGIONS=""
DELETE_FAIL=""

# 1. Normal status=off droplets older than RAPID_OFF_MAX_AGE_MINUTES (241s) never trip.
rm -f "$BREAKER_STATE"
DROPLETS=$(make_off_droplets 5 241) QUEUED=1 QUEUED_LARGE=0 BUSY=0 BUSY_LARGE=0
run_logged 0
check "status=off droplets older than RAPID_OFF_MAX_AGE_MINUTES do not trip breaker" 1 5

# 2. Failed DELETEs do not count toward rapid-off threshold.
rm -f "$BREAKER_STATE"
DROPLETS=$(make_off_droplets 5 60) QUEUED=1 QUEUED_LARGE=0 BUSY=0 BUSY_LARGE=0 DELETE_FAIL="1 2 3 4 5"
run_logged 1
if [[ -f $BREAKER_STATE ]]; then
  echo "FAIL: failed DELETEs created breaker state"
  cat "$BREAKER_STATE"
  exit 1
fi
echo "PASS: failed DELETEs on rapid-off droplets do not count toward threshold"
DELETE_FAIL=""

# 3. Rapid-off droplets at exact 240s boundary accumulate across ticks and trip at threshold.
rm -f "$BREAKER_STATE"
DROPLETS=$(make_off_droplets 3 240) QUEUED=1 QUEUED_LARGE=0 BUSY=0 BUSY_LARGE=0
run_logged 0
check "3 rapid-off droplets at 240s boundary stay below threshold and still create" 1 3

TEST_NOW=$((TEST_NOW + 60))
DROPLETS=$(make_off_droplets 2 195) QUEUED=2 QUEUED_LARGE=1 BUSY=0 BUSY_LARGE=0
run_logged 1
if [[ $TICK_OUT != *"circuit breaker open:"* ]]; then
  echo "FAIL: tripping tick did not log circuit breaker open"
  echo "$TICK_OUT"
  exit 1
fi
check "5 rapid-off droplets within window trip breaker and skip creates while reaping" 0 2

# 4. Single-slot pool (MAX_LARGE_DROPLETS=1) failing one droplet every 4m (reaped at 3m15s-4m) trips.
rm -f "$BREAKER_STATE"
for i in 1 2 3 4; do
  TEST_NOW=$((TEST_NOW + 240))
  DROPLETS=$(make_off_droplets 1 215) QUEUED=0 QUEUED_LARGE=1 BUSY=0 BUSY_LARGE=0
  run_logged 0
done
TEST_NOW=$((TEST_NOW + 240))
DROPLETS=$(make_off_droplets 1 215) QUEUED=0 QUEUED_LARGE=1 BUSY=0 BUSY_LARGE=0
run_logged 1
if [[ $TICK_OUT != *"circuit breaker open:"* ]]; then
  echo "FAIL: single-slot large pool loop did not trip breaker"
  echo "$TICK_OUT"
  exit 1
fi
check "single-slot pool failing one droplet every 4m trips breaker on 5th failure" 0 1

# 5. During cooldown (including 1s before expiry), keep reaping, skip creates and queue scan.
TEST_NOW=$((TEST_NOW + RAPID_OFF_COOLDOWN_SECONDS - 1))
DROPLETS=$(make_off_droplets 2 60) QUEUED=2 QUEUED_LARGE=1 BUSY=0 BUSY_LARGE=0
run_logged 1
if [[ $TICK_OUT != *"circuit breaker open:"* ]] || grep -q "actions/runs" "$CALLS_FILE"; then
  echo "FAIL: cooldown tick did not stay open or scanned runs"
  echo "$TICK_OUT"
  cat "$CALLS_FILE"
  exit 1
fi
check "during cooldown controller keeps reaping and creates nothing" 0 2

# 6. Cooldown expiry closes breaker and self-heals droplet creation.
TEST_NOW=$((TEST_NOW + 1))
DROPLETS="" QUEUED=1 QUEUED_LARGE=1 BUSY=0 BUSY_LARGE=0
run_logged 0
if [[ $TICK_OUT != *"circuit breaker closed:"* ]] || [[ -f $BREAKER_STATE ]]; then
  echo "FAIL: cooldown expiry did not close breaker cleanly"
  echo "$TICK_OUT"
  exit 1
fi
check "cooldown expiry closes breaker and resumes droplet creation" 2 0

# 7. A busy runner (in default or large pool) prevents tripping and clears an open breaker.
rm -f "$BREAKER_STATE"
DROPLETS=$(make_off_droplets 5 60) QUEUED=2 QUEUED_LARGE=0 BUSY=1 BUSY_LARGE=0
run_logged 0
if [[ -f $BREAKER_STATE ]]; then
  echo "FAIL: busy runner left breaker state behind"
  exit 1
fi
check "busy default-pool runner prevents trip and resets breaker state" 2 5

# Trip breaker, then verify a busy large-pool runner clears the open breaker immediately.
DROPLETS=$(make_off_droplets 5 60) QUEUED=1 QUEUED_LARGE=0 BUSY=0 BUSY_LARGE=0
run_logged 1
DROPLETS="" QUEUED=1 QUEUED_LARGE=0 BUSY=0 BUSY_LARGE=1
run_logged 0
if [[ -f $BREAKER_STATE ]]; then
  echo "FAIL: busy large-pool runner did not clear open breaker"
  exit 1
fi
check "busy large-pool runner clears open breaker and resumes creation" 1 0

# 8. Entries older than RAPID_OFF_WINDOW_SECONDS are pruned and do not trip.
rm -f "$BREAKER_STATE"
DROPLETS=$(make_off_droplets 3 60) QUEUED=1 QUEUED_LARGE=0 BUSY=0 BUSY_LARGE=0
run_logged 0
TEST_NOW=$((TEST_NOW + RAPID_OFF_WINDOW_SECONDS + 1))
DROPLETS=$(make_off_droplets 2 60) QUEUED=1 QUEUED_LARGE=0 BUSY=0 BUSY_LARGE=0
run_logged 0
check "rapid-off entries older than RAPID_OFF_WINDOW_SECONDS are pruned" 1 2

# 9. Corrupt state file recovers cleanly without blocking creation.
printf 'garbage\nnot-a-number\n' >"$BREAKER_STATE"
DROPLETS="" QUEUED=1 QUEUED_LARGE=0 BUSY=0 BUSY_LARGE=0
run_logged 0
if [[ -f $BREAKER_STATE ]]; then
  echo "FAIL: corrupt breaker state file was not cleaned up"
  exit 1
fi
check "corrupt breaker state file recovers cleanly" 1 0

# 10. GitHub runners API failure during active breaker skips creates and preserves cooldown.
DROPLETS=$(make_off_droplets 5 60) QUEUED=1 QUEUED_LARGE=0 BUSY=0 BUSY_LARGE=0
run_logged 1
gh_api() {
  local path=$1; shift
  echo "gh $path $*" >>"$CALLS_FILE"
  case "$path" in
    */actions/runners\?*) return 22 ;;
    *) echo "Unexpected GitHub API request: $path" >&2; return 1 ;;
  esac
}
DROPLETS="" QUEUED=1 QUEUED_LARGE=0
run_logged 1
if [[ ! -f $BREAKER_STATE ]]; then
  echo "FAIL: runner API failure dropped breaker state"
  exit 1
fi
check "runner API failure while breaker is open skips creates and keeps cooldown state" 0 0
