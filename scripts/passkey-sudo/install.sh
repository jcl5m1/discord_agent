#!/bin/bash
# Passkey sudo (#2649): install the root helper on this machine (Linux; macOS: install-macos.sh), and enroll passkeys.
#
#   sudo bash install.sh [--keys FILE] [--enroll FINGERPRINT] [--helper FILE]
#
# It copies harness/passkey_sudo.py to /opt/passkey-sudo (root-owned), writes /etc/passkey-sudo/config.json,
# installs /usr/local/sbin/passkey-sudo, /usr/local/bin/passkey-sudo-client and passkey-sudo.service, and
# starts the service. The agent user is the user that ran sudo ($SUDO_USER).
# With --keys (or a key file in the agent user's ~/.local/state/passkey-sudo/keys.json), it then shows each
# new passkey of the file with its fingerprint and asks y/N. --enroll: only the passkey with that fingerprint,
# with no y/N (the fingerprint in the command is the confirmation); it exits 1 when that key is not enrolled.
# Run it again to update the helper; enrolled passkeys stay.
# macOS (#2650): it runs install-macos.sh (launchd, a root-owned venv); that one also takes --agent USER.
set -euo pipefail

# $0, not BASH_SOURCE: passkey sudo runs a root-owned copy of this script with $0 set to the original path.
here=$(cd "$(dirname "$0")" && pwd)
if [ "$(uname -s)" = Darwin ]; then
  exec /bin/bash "$here/install-macos.sh" "$@"
fi
helper=""
keys=""
fingerprint=""
while [ $# -gt 0 ]; do
  case "$1" in
    --keys) keys=$2; shift 2 ;;
    --enroll) fingerprint=$2; shift 2 ;;
    --helper) helper=$2; shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" != 0 ]; then
  echo "Run this with sudo: sudo bash $0 $*" >&2
  exit 1
fi
agent=${SUDO_USER:-}
if [ -z "$agent" ] || [ "$agent" = root ]; then
  echo "Run this with sudo from the agent user's account (SUDO_USER is not set)." >&2
  exit 1
fi
agent_home=$(getent passwd "$agent" | cut -d: -f6)
if [ -z "$helper" ]; then
  if [ -f "$here/passkey_sudo.py" ]; then helper=$here/passkey_sudo.py; else helper=$here/../../harness/passkey_sudo.py; fi
fi
[ -f "$helper" ] || { echo "No helper file: $helper" >&2; exit 1; }
if [ -z "$keys" ] && [ -f "$here/keys.json" ]; then keys=$here/keys.json; fi
if [ -z "$keys" ] && [ -f "$agent_home/.local/state/passkey-sudo/keys.json" ]; then
  keys=$agent_home/.local/state/passkey-sudo/keys.json
fi

python=/usr/bin/python3
if ! "$python" -I -c 'import cryptography' 2>/dev/null; then
  if command -v apt-get >/dev/null; then
    echo "Installing python3-cryptography (apt)..."
    apt-get install -y python3-cryptography >/dev/null
  else
    echo "The system Python ($python) needs the cryptography package. Install it with the system package manager." >&2
    exit 1
  fi
fi

install -d -o root -g root -m 0755 /opt/passkey-sudo /etc/passkey-sudo
install -o root -g root -m 0644 "$helper" /opt/passkey-sudo/passkey_sudo.py
printf '#!/bin/sh\nexec %s -I /opt/passkey-sudo/passkey_sudo.py "$@"\n' "$python" > /usr/local/sbin/passkey-sudo
printf '#!/bin/sh\nexec %s -I /opt/passkey-sudo/passkey_sudo.py client\n' "$python" > /usr/local/bin/passkey-sudo-client
chown root:root /usr/local/sbin/passkey-sudo /usr/local/bin/passkey-sudo-client
chmod 0755 /usr/local/sbin/passkey-sudo /usr/local/bin/passkey-sudo-client
"$python" -I - "$agent" "$(hostname -s)" > /etc/passkey-sudo/config.json.new <<'PY'
import json, sys
print(json.dumps({"agent_user": sys.argv[1], "host": sys.argv[2],
                  "rp_id": "28palomas-rtx3090.tail3fa327.ts.net",
                  "origin": "https://28palomas-rtx3090.tail3fa327.ts.net:8100"}, indent=1))
PY
chmod 0644 /etc/passkey-sudo/config.json.new
mv /etc/passkey-sudo/config.json.new /etc/passkey-sudo/config.json
install -d -o root -g root -m 0700 /var/lib/passkey-sudo
install -o root -g root -m 0644 "$here/passkey-sudo.service" /etc/systemd/system/passkey-sudo.service
systemctl daemon-reload
systemctl enable passkey-sudo.service >/dev/null
systemctl restart passkey-sudo.service
sleep 1
if systemctl is-active --quiet passkey-sudo.service; then
  echo "passkey-sudo runs on $(hostname -s) (agent user $agent)."
else
  echo "passkey-sudo did not start: journalctl -u passkey-sudo" >&2
  exit 1
fi

enrolled=0
if [ -n "$fingerprint" ]; then
  # An explicit fingerprint is the confirmation (the user saw it in the command): no y/N, which also works
  # with no TTY (a passkey approval). Not enrolled: exit 1 after the list.
  if [ -n "$keys" ] && /usr/local/sbin/passkey-sudo enroll --yes --keys "$keys" "$fingerprint"; then
    enrolled=1
  else
    echo "Not enrolled: $fingerprint (key file: ${keys:-none})." >&2
  fi
elif [ -n "$keys" ]; then
  /usr/local/sbin/passkey-sudo enroll --keys "$keys" || true
fi
/usr/local/sbin/passkey-sudo list
if [ -n "$fingerprint" ] && [ "$enrolled" != 1 ]; then exit 1; fi
