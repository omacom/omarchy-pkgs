#!/bin/bash
# Create the controller droplet with plain curl. Run from a laptop, once.
#
#   DIGITALOCEAN_TOKEN=... GITHUB_TOKEN=... DO_SSH_KEYS='[123]' ci/controller-box/create.sh [branch]
#
# The DO token given here is installed in /etc/omarchy-controller.env on the
# box after boot, so it must be the token for the account that should pay for
# builder droplets.
set -euo pipefail
here=$(dirname "$0")
: "${DIGITALOCEAN_TOKEN:?}" "${GITHUB_TOKEN:?}"
if [[ $DIGITALOCEAN_TOKEN == *[$'\r\n"\\']* || $GITHUB_TOKEN == *[$'\r\n"\\']* ]]; then
  echo "DIGITALOCEAN_TOKEN and GITHUB_TOKEN must not contain newlines, quotes, or backslashes" >&2
  exit 1
fi
REPO=${REPO:-omacom/omarchy-pkgs}
BRANCH=${1:-master}
REGION=${REGION:-ric1}
NAME=${NAME:-omarchy-controller}
if [[ $BRANCH == -* || $BRANCH == HEAD ]] || ! git check-ref-format "refs/heads/$BRANCH" >/dev/null 2>&1; then
  echo "BRANCH must be a valid git branch name" >&2
  exit 1
fi
ws=$'[ \t\r\n]*'
key_re='([1-9][0-9]*|"[[:xdigit:]]{2}(:[[:xdigit:]]{2}){15}")'
keys_re="^${ws}\[${ws}${key_re}(${ws},${ws}${key_re})*${ws}\]${ws}$"
validate_do_keys() {
  if ! [[ $2 =~ $keys_re ]]; then
    echo "$1 must be a non-empty JSON array of DigitalOcean SSH key IDs or fingerprints" >&2
    exit 1
  fi
  jq -ce . <<<"$2"
}
if [[ ${DO_SSH_KEYS+set} != set && ${SSH_KEYS+set} != set ]]; then
  echo "DO_SSH_KEYS must be a non-empty JSON array of DigitalOcean SSH key IDs or fingerprints" >&2
  exit 1
fi
do_ssh_keys_json=""
if [[ ${DO_SSH_KEYS+set} == set ]]; then
  do_ssh_keys_json=$(validate_do_keys DO_SSH_KEYS "$DO_SSH_KEYS")
fi
if [[ ${SSH_KEYS+set} == set ]]; then
  controller_ssh_keys_json=$(validate_do_keys SSH_KEYS "$SSH_KEYS")
else
  controller_ssh_keys_json=$do_ssh_keys_json
fi

do_api() { # do_api <path> [curl args...]
  local path=$1; shift
  curl -fsS --connect-timeout 10 --max-time 30 \
    --config /dev/fd/3 \
    -H "Content-Type: application/json" "https://api.digitalocean.com/v2/$path" "$@" \
    3<<<"header = \"Authorization: Bearer $DIGITALOCEAN_TOKEN\""
}

sed_escape() { printf '%s' "$1" | sed 's/[\\&|]/\\&/g'; }
render_cloud_init() {
  sed -e "s|^ssh_authorized_keys: __SSH_KEYS_JSON__\$|ssh_authorized_keys: $(sed_escape "$1")|" \
      -e "s|^  - git clone --depth 1 --branch __BRANCH__ __REPO_URL__ /opt/omarchy-pkgs\$|  - $(sed_escape "$2")|" \
      "$here/cloud-init.yaml"
}
template_check=$(render_cloud_init "" "")
if grep -Eq '^[[:space:]]*([^#[:space:]].*)?__[A-Z0-9_]+__' <<<"$template_check"; then
  echo "unsubstituted placeholder in cloud-init.yaml" >&2
  exit 1
fi

# Public keys authorized for root, fetched from each operator's GitHub keys.
# Override with ADMIN_GITHUB_USERS.
ADMIN_GITHUB_USERS=${ADMIN_GITHUB_USERS:-ryanrhughes dhh emirb}
ssh_keys_raw=""
for u in $ADMIN_GITHUB_USERS; do
  user_keys=$(curl -fsS "https://github.com/$u.keys")
  [[ $user_keys =~ [^[:space:]] ]] || { echo "no ssh keys fetched for $u" >&2; exit 1; }
  ssh_keys_raw+="$user_keys"$'\n'
done
ssh_keys_json=$(jq -Rsc 'split("\n") | map(sub("\\r$"; "") | select(test("\\S"))) | select(length > 0)' <<<"$ssh_keys_raw")
[[ -n $ssh_keys_json ]] || { echo "no ssh keys fetched for $ADMIN_GITHUB_USERS" >&2; exit 1; }

clone_cmd=$(jq -nc --arg branch "$BRANCH" --arg url "https://github.com/$REPO.git" \
  '["git","clone","--depth","1","--branch",$branch,$url,"/opt/omarchy-pkgs"]')

sed_args=(
  "s|^DIGITALOCEAN_TOKEN=.*|DIGITALOCEAN_TOKEN=$(sed_escape "$DIGITALOCEAN_TOKEN")|"
  "s|^GITHUB_TOKEN=.*|GITHUB_TOKEN=$(sed_escape "$GITHUB_TOKEN")|"
  "s|^REPO=.*|REPO=$(sed_escape "$REPO")|"
  "s|^SSH_KEYS_JSON=.*|SSH_KEYS_JSON=$(sed_escape "$ssh_keys_json")|"
)
if [[ -n $do_ssh_keys_json ]]; then
  sed_args+=("s|^DO_SSH_KEYS=.*|DO_SSH_KEYS=$do_ssh_keys_json|")
fi
env_file=$(printf '%s\n' "${sed_args[@]}" | sed -f /dev/stdin "$here/controller.env.example")
env_bytes=$(printf '%s\n' "$env_file" | wc -c | tr -d '[:space:]')
userdata=$(render_cloud_init "$ssh_keys_json" "$clone_cmd")
body=$(jq -n --arg name "$NAME" --arg region "$REGION" --arg ud "$userdata" --argjson keys "$controller_ssh_keys_json" \
  '{name:$name, region:$region, size:"s-1vcpu-1gb", image:"ubuntu-24-04-x64", tags:["omarchy-controller"], user_data:$ud, ssh_keys:$keys}')

# Refuse to create a second one.
existing=$(do_api "droplets?tag_name=omarchy-controller" | jq '.droplets | length')
if (( existing > 0 )); then echo "a controller droplet already exists" >&2; exit 1; fi

known_hosts=$(mktemp)
creating=0
droplet_id=""
ready=0
installed=0
cleanup() {
  rm -f "$known_hosts"
  if [[ -n $droplet_id && $installed == 0 ]]; then
    if (( ready )); then
      echo "setup of controller droplet $droplet_id did not complete (it may already hold /etc/omarchy-controller.env and have running timers); delete it (doctl compute droplet delete $droplet_id) and check for omarchy-builder droplets before rerunning create.sh, or on the box install /etc/omarchy-controller.env if missing (root:controller, 0640) and run: cd /etc/systemd/system && systemctl enable --now omarchy-*.timer" >&2
    else
      echo "setup of controller droplet $droplet_id did not complete before cloud-init finished; delete it (doctl compute droplet delete $droplet_id) before rerunning create.sh" >&2
    fi
  elif (( creating )) && [[ -z $droplet_id ]]; then
    echo "controller droplet creation did not return an id; check DigitalOcean for any droplet tagged omarchy-controller before rerunning create.sh" >&2
  fi
}
trap cleanup EXIT

creating=1
created=$(do_api droplets -X POST --data-binary @- <<<"$body")
droplet_id=$(jq -er '.droplet.id | select(type == "number" and . == floor and . > 0)' <<<"$created")
droplet_name=$(jq -er '.droplet.name | strings' <<<"$created")
echo "created $droplet_name id=$droplet_id"

# Wait for a public IPv4 address, then install /etc/omarchy-controller.env over SSH.
ip=""
for (( i = 0; i < 60; i++ )); do
  ip=$(do_api "droplets/$droplet_id" | jq -r '[.droplet.networks.v4[]? | select(.type == "public") | .ip_address | strings][0] // empty') || ip=""
  [[ -n $ip ]] && break
  sleep 2
done
if [[ -z $ip ]]; then
  echo "timed out waiting for public IPv4 on droplet $droplet_id" >&2
  exit 1
fi

ssh_opts=(
  -a
  -S none
  -T
  -o BatchMode=no
  -o ConnectTimeout=5
  -o ServerAliveInterval=5
  -o ServerAliveCountMax=3
  -o LogLevel=INFO
  -o PasswordAuthentication=no
  -o KbdInteractiveAuthentication=no
  -o "UserKnownHostsFile=\"$known_hosts\""
  -o GlobalKnownHostsFile=/dev/null
)
if ssh -F /dev/null -G -o KnownHostsCommand=none -- localhost >/dev/null 2>&1; then
  ssh_opts+=(-o KnownHostsCommand=none)
fi
ssh_err=""
for (( i = 0; i < 60; i++ )); do
  if ssh_err=$(ssh -n "${ssh_opts[@]}" -o StrictHostKeyChecking=ask -- "root@$ip" 'fin=0; [ ! -f /run/cloud-init/result.json ] || fin=1
rc=0; st=$(cloud-init status 2>/dev/null) || rc=$?
if getent group controller >/dev/null && [ -f /var/lib/cloud/instance/omarchy-controller-ready ]; then exit 0; fi
if [ "$fin" = 1 ]; then echo "cloud-init failed ($st, exit $rc)" >&2; fi
exit 1' 2>&1); then
    ready=1
    break
  fi
  [[ -z $ssh_err ]] || printf '%s\n' "$ssh_err" >&2
  if [[ $ssh_err == *"Host key verification failed"* || $ssh_err == *"cloud-init failed"* ]]; then
    exit 1
  fi
  sleep 5
done
if (( ! ready )); then
  echo "timed out waiting for SSH and cloud-init on root@$ip (droplet $droplet_id)" >&2
  exit 1
fi

printf '%s\n' "$env_file" | ssh "${ssh_opts[@]}" -o StrictHostKeyChecking=yes -- "root@$ip" 'set -eu
tmp=$(mktemp /etc/.omarchy-controller.env.XXXXXX)
trap '\''rm -f "$tmp"'\'' EXIT
trap '\''exit 1'\'' HUP INT TERM
cat >"$tmp"
[ "$(wc -c <"$tmp")" -eq '"$env_bytes"' ]
chown root:controller "$tmp"
chmod 0640 "$tmp"
mv -f "$tmp" /etc/omarchy-controller.env
for u in /etc/systemd/system/omarchy-*.timer; do
  systemctl enable --now "${u##*/}"
done'
installed=1
echo "installed /etc/omarchy-controller.env on $ip"
