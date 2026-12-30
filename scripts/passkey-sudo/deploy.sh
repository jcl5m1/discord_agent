#!/bin/bash
# Passkey sudo (#2649): install the helper on another Linux machine over ssh, and enroll your passkey there.
#
#   bash deploy.sh <ssh host> [FINGERPRINT]
#
# Run it as the agent user (not with sudo) on the machine of the dashboard. It copies the helper, install.sh,
# the unit and the key file (~/.local/state/passkey-sudo/keys.json: public keys only) to
# <host>:~/.cache/passkey-sudo-install/, then runs install.sh there with sudo. sudo asks for the password of
# that machine; install.sh shows the passkey fingerprint and asks y/N.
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

dest=.cache/passkey-sudo-install
ssh -- "$host" "mkdir -p $dest"
scp -q "$repo/harness/passkey_sudo.py" "$here/install.sh" "$here/passkey-sudo.service" "$host:$dest/"
scp -q "$keys" "$host:$dest/keys.json"
ssh -t -- "$host" "sudo bash $dest/install.sh --keys $dest/keys.json${fingerprint:+ --enroll $fingerprint}"
