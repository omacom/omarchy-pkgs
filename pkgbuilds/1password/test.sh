#!/bin/bash
set -euo pipefail

source "$(dirname "$0")/1password.install"
APP_DIR=$(mktemp -d)
BIN_DIR="$APP_DIR/bin"
mkdir "$BIN_DIR"
alias_path="$APP_DIR/onepassword-mcp"
command_path="$BIN_DIR/1password-mcp"
owned_path=""
pacman() {
  [[ $1 == -Qlq && $owned_path != error ]] || return 1
  printf "%s\n" "$owned_path"
}
trap 'rm -rf "$APP_DIR"' EXIT
POLICY_FILE="$APP_DIR/policy"
PASSWD_FILE="$APP_DIR/passwd"
echo 'alice:x:1000:1000::/home/alice:/bin/bash' > "$PASSWD_FILE"

declare -A groups=() ownership=()
browser="$APP_DIR/1Password-BrowserSupport"
server="$APP_DIR/1password-mcp"
pam="$APP_DIR/pam-mcp"
failure=""

getent() {
  [[ $1 == group && -v groups[$2] ]]
}

groupadd() {
  [[ $failure != groupadd && ! -v groups[$1] ]] || return 1
  groups[$1]=1
}

groupdel() {
  [[ -v groups[$1] ]] || return 1
  unset 'groups[$1]'
}

chgrp() {
  [[ -v groups[$1] && $failure != "$2" ]] || return 1
  ownership[$2]=$1
}

chown() {
  [[ -v groups[${1#root:}] && $failure != "$2" ]] || return 1
  ownership[$2]=$1
}

unpack() {
  ownership=()
  touch "$browser" "$server" "$pam"
  chmod 755 "$browser" "$server" "$pam"
  echo '<annotate key="org.freedesktop.policykit.owner">unix-user:root</annotate>' > "$POLICY_FILE"
}

assert_install() {
  [[ $(readlink "$alias_path") == "$server" ]]
  [[ $(readlink "$command_path") == "$server" ]]
  [[ ${ownership[$browser]} == onepassword ]]
  [[ ${ownership[$server]} == root:onepassword-mcp ]]
  [[ ${ownership[$pam]} == root:onepassword-mcp ]]
  [[ $(stat -c %a "$browser" "$server" "$pam" | sort -u) == 2755 ]]
  grep -q '>unix-user:alice<' "$POLICY_FILE"
}

pre_install
unpack
post_install
assert_install
# Model the vendor repair on an older installation.
pre_remove
[[ ! -L $alias_path && ! -L $command_path ]]
ln -s "$server" "$alias_path"
ln -s "$server" "$command_path"
before=$(stat -c %i "$alias_path" "$command_path")
post_upgrade
assert_install
[[ $(stat -c %i "$alias_path" "$command_path") == "$before" ]]
echo 'PASS: manual repair survives upgrade without replacing either link'

unset 'groups[onepassword-mcp]'
for upgrade in first repeat; do
  pre_upgrade
  unpack
  post_upgrade
  assert_install
  echo "PASS: $upgrade upgrade"
done

unpack
rm "$pam"
post_upgrade
[[ $(stat -c %a "$server") == 2755 ]]

for hook in post_install post_upgrade; do
  for failure in "$browser" "$server" "$pam" groupadd policy; do
    unpack
    if [[ $failure == groupadd ]]; then
      unset 'groups[onepassword-mcp]'
    elif [[ $failure == policy ]]; then
      rm "$POLICY_FILE"
    fi
    if "$hook" 2>"$APP_DIR/errors"; then
      echo "FAIL: $hook ignored $failure" >&2
      exit 1
    fi
    for file in "$browser" "$server" "$pam"; do
      if [[ $failure == "$file" || ($failure == groupadd && $file != "$browser") ]]; then
        [[ $(stat -c %a "$file") == 755 ]]
      else
        [[ $(stat -c %a "$file") == 2755 ]]
      fi
    done
    if [[ $failure != policy ]]; then
      grep -q '>unix-user:alice<' "$POLICY_FILE"
    fi
  done
  echo "PASS: $hook reports failures and runs independent steps"
done

unpack
owned_path=error
if pre_remove; then exit 1; fi
[[ -L $command_path && -L $alias_path ]]
owned_path="$command_path"
pre_remove
[[ -L $command_path && ! -L $alias_path ]]
unlink "$command_path"
post_upgrade
[[ ! -L $command_path ]]
owned_path=""
echo 'local file' > "$command_path"
unlink "$alias_path"
ln -s "$APP_DIR/missing" "$alias_path"
if post_upgrade; then exit 1; fi
pre_remove
[[ $(cat "$command_path") == "local file" ]]
[[ $(readlink "$alias_path") == "$APP_DIR/missing" ]]
echo 'PASS: preserve package-owned paths, files and unrelated dangling links'

post_remove
[[ ${#groups[@]} == 0 ]]
post_remove
echo 'PASS: removal tolerates absent groups'
