#!/bin/bash
# Passkey sudo (#2649, #2650): install the helper on another machine over ssh, and enroll your passkey there.
#
#   bash deploy.sh <ssh host> [FINGERPRINT]
#
# Run it as the agent user (not with sudo) on the machine of the dashboard. It copies the helper, install.sh,
# the service files and the key file (~/.local/state/passkey-sudo/keys.json: public keys only) to the host
# (Linux: ~/.cache/passkey-sudo-install/; macOS: ~/agent-work/passkey-sudo-install/), then runs install.sh there
# with sudo. sudo asks for the password of that machine; install.sh shows the passkey fingerprint and asks y/N.
# macOS: the ssh user is the agent user (install.sh --agent). If that user is not an admin, it cannot use sudo:
# the script then prints the command to run on the Mac from an admin account, and exits with code 3.
set -euo pipefail

host=${1:?usage: bash deploy.sh <ssh host> [fingerprint]}
fingerprint=${2:-}
# $0, not BASH_SOURCE: passkey sudo runs a root-owned copy of this script with $0 set to the original path.
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
keys=${PASSKEY_SUDO_KEYS:-$HOME/.local/state/passkey-sudo/keys.json}
[ -f "$keys" ] || { echo "No key file $keys: enroll a passkey in the dashboard first (More, Passkey)." >&2; exit 1; }
case "$host" in -*|*[!A-Za-z0-9._-]*) echo "bad host name: $host" >&2; exit 2 ;; esac
case "$fingerprint" in *[!0-9a-f-]*) echo "bad fingerprint: $fingerprint" >&2; exit 2 ;; esac

# One line: the system, the ssh user, its home, and "admin" if that user is in the macOS admin group.
read -r os user home admin < <(ssh -- "$host" \
  'echo "$(uname -s) $(id -un) $HOME $(id -Gn 2>/dev/null | tr " " "\n" | grep -qx admin && echo admin || echo -)"') || true
[ -n "${home:-}" ] || { echo "No answer from $host over ssh." >&2; exit 1; }
files=("$repo/harness/passkey_sudo.py" "$here/install.sh")
if [ "$os" = Darwin ]; then
  dest=agent-work/passkey-sudo-install
  files+=("$here/install-macos.sh" "$here/passkey-sudo.plist")
else
  dest=.cache/passkey-sudo-install
  files+=("$here/passkey-sudo.service")
fi
ssh -- "$host" "mkdir -p $dest"
scp -q "${files[@]}" "$host:$dest/"
scp -q "$keys" "$host:$dest/keys.json"
args="--keys $home/$dest/keys.json${fingerprint:+ --enroll $fingerprint}"
if [ "$os" = Darwin ]; then
  args="--agent $user $args"
  if [ "$admin" != admin ]; then
    echo "Copied the files to $host:$home/$dest/."
    echo "$user on $host is not an admin, so it cannot use sudo. On $host, in a Terminal of an admin account, run:"
    echo "  sudo bash $home/$dest/install.sh $args"
    exit 3
  fi
fi
ssh -t -- "$host" "sudo bash $home/$dest/install.sh $args"
