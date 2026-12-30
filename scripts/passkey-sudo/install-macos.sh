#!/bin/bash
# Passkey sudo (#2650): install the root helper on macOS (launchd), and enroll passkeys.
#
#   sudo bash install.sh --agent USER [--keys FILE] [--enroll FINGERPRINT] [--helper FILE] [--python FILE]
#   bash install-macos.sh --plan --agent USER [...]     (show each step; change nothing; no root needed)
#
# install.sh runs this file on macOS. Run it from an admin account: the agent user (for example pfbuild) need not
# be an admin. --agent names the agent user (default: $SUDO_USER).
# - Python: a root-owned venv /opt/passkey-sudo/venv, made with the system Python (/usr/bin/python3 of Xcode or the
#   Command Line Tools, else the python.org Python). pip installs `cryptography` in it as root (wheels only).
#   The script refuses a Python that the agent user can change (passkey_sudo.py check-python). Homebrew's Python
#   belongs to the user that installed Homebrew, so it is not used.
# - It copies harness/passkey_sudo.py to /opt/passkey-sudo, writes /etc/passkey-sudo/config.json, installs
#   /usr/local/sbin/passkey-sudo, /usr/local/bin/passkey-sudo-client and the launchd daemon
#   /Library/LaunchDaemons/com.placeframe.passkey-sudo.plist, and starts it.
#   Socket: /var/run/passkey-sudo/sock. State and log: /var/db/passkey-sudo. Daemon output: /var/log/passkey-sudo.log.
# - Then it enrolls passkeys as install.sh does (--keys, or keys.json next to this file, or the agent user's
#   ~/.local/state/passkey-sudo/keys.json): it shows each fingerprint and asks y/N.
# Run it again to update the helper; enrolled passkeys stay. bash 3.2 (the macOS /bin/bash).
set -euo pipefail
umask 022

# $0, not BASH_SOURCE: passkey sudo runs a root-owned copy of a script with $0 set to the original path.
here=$(cd "$(dirname "$0")" && pwd)
helper=""
keys=""
fingerprint=""
agent=${SUDO_USER:-}
python=""
plan=0
while [ $# -gt 0 ]; do
  case "$1" in
    --agent) agent=$2; shift 2 ;;
    --keys) keys=$2; shift 2 ;;
    --enroll) fingerprint=$2; shift 2 ;;
    --helper) helper=$2; shift 2 ;;
    --python) python=$2; shift 2 ;;
    --plan) plan=1; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

label=com.placeframe.passkey-sudo
plist=/Library/LaunchDaemons/$label.plist
opt=/opt/passkey-sudo
venv=$opt/venv
sock=/var/run/passkey-sudo/sock
state=/var/db/passkey-sudo
client=/usr/local/bin/passkey-sudo-client

# run CMD...: run it (with --plan: print it).
run() {
  if [ "$plan" = 1 ]; then echo "+ $*"; else "$@"; fi
}
# put FILE MODE: write stdin to FILE (root:wheel, MODE), atomically (with --plan: print it).
put() {
  if [ "$plan" = 1 ]; then
    echo "+ write $1 (root:wheel $2):"
    sed 's/^/    /'
  else
    cat > "$1.new"
    chown root:wheel "$1.new"
    chmod "$2" "$1.new"
    mv -f "$1.new" "$1"
  fi
}

if [ "$plan" != 1 ] && [ "$(id -u)" != 0 ]; then
  echo "Run this with sudo from an admin account: sudo bash $0 --agent <agent user>" >&2
  exit 1
fi
case "$agent" in
  ""|root) echo "Name the agent user: --agent USER (for example --agent pfbuild)." >&2; exit 1 ;;
  -*|*[!A-Za-z0-9._-]*) echo "bad user name: $agent" >&2; exit 2 ;;
esac
case "$fingerprint" in *[!0-9a-f-]*) echo "bad fingerprint: $fingerprint" >&2; exit 2 ;; esac
if ! id -u "$agent" >/dev/null 2>&1; then
  echo "No user $agent on this machine." >&2
  exit 1
fi
agent_home=""
if command -v dscl >/dev/null 2>&1; then
  agent_home=$(dscl . -read "/Users/$agent" NFSHomeDirectory 2>/dev/null | awk 'NR == 1 { print $2 }')
fi
if [ -z "$agent_home" ]; then agent_home=$(eval echo "~$agent"); fi
if [ -z "$helper" ]; then
  if [ -f "$here/passkey_sudo.py" ]; then helper=$here/passkey_sudo.py; else helper=$(cd "$here/../../harness" && pwd)/passkey_sudo.py; fi
fi
[ -f "$helper" ] || { echo "No helper file: $helper" >&2; exit 1; }
[ -f "$here/passkey-sudo.plist" ] || { echo "No launchd file: $here/passkey-sudo.plist" >&2; exit 1; }
if [ -z "$keys" ] && [ -f "$here/keys.json" ]; then keys=$here/keys.json; fi
if [ -z "$keys" ] && [ -f "$agent_home/.local/state/passkey-sudo/keys.json" ]; then
  keys=$agent_home/.local/state/passkey-sudo/keys.json
fi

# The system Python. /usr/bin/python3 without the Command Line Tools opens an install dialog: test xcode-select first.
if [ -z "$python" ]; then
  if [ "$(uname -s)" != Darwin ]; then
    python=/usr/bin/python3  # --plan on another system (tests)
  elif xcode-select -p >/dev/null 2>&1 && [ -x /usr/bin/python3 ]; then
    python=/usr/bin/python3
  elif [ -x /Library/Frameworks/Python.framework/Versions/Current/bin/python3 ]; then
    python=/Library/Frameworks/Python.framework/Versions/Current/bin/python3
  else
    echo "No system Python: run xcode-select --install (Command Line Tools), or install Python from python.org." >&2
    exit 1
  fi
fi
python_path=$(command -v "$python" || true)
[ -n "$python_path" ] || { echo "No Python $python" >&2; exit 1; }
if ! "$python" -I "$helper" check-python --agent "$agent" --path "$python_path"; then
  echo "Refused: $agent can change files of $python (see above). Root must not run it. Use --python with a root-owned Python." >&2
  exit 1
fi
echo "Python: $python ($("$python" -I -c 'import sys; print(sys.version.split()[0])')). Agent user: $agent ($agent_home)."

run install -d -o root -g wheel -m 0755 "$opt" /etc/passkey-sudo /usr/local/sbin /usr/local/bin
# A venv that works and has cryptography stays (an update needs no network). Else: a new venv, packages as root.
if [ "$plan" = 1 ] || ! "$venv/bin/python3" -I -c 'import cryptography' >/dev/null 2>&1; then
  echo "Making the root-owned venv $venv and installing cryptography (pip, wheels only)..."
  run "$python" -I -m venv --clear "$venv"
  run env -i HOME=/var/root PATH=/usr/bin:/bin PIP_CONFIG_FILE=/dev/null "$venv/bin/python3" -I -m pip install \
    --quiet --no-cache-dir --disable-pip-version-check --only-binary :all: --upgrade pip "cryptography>=42"
fi
run "$venv/bin/python3" -I -c "import cryptography; print('cryptography', cryptography.__version__)"
run install -o root -g wheel -m 0644 "$helper" "$opt/passkey_sudo.py"
run chown -R root:wheel "$opt"
run chmod -R go-w "$opt"
printf '#!/bin/sh\nexec %s -I %s "$@"\n' "$venv/bin/python3" "$opt/passkey_sudo.py" | put /usr/local/sbin/passkey-sudo 0755
printf '#!/bin/sh\nexec %s -I %s client\n' "$venv/bin/python3" "$opt/passkey_sudo.py" | put "$client" 0755
"$python" -I - "$agent" "$(hostname -s)" "$state" "$sock" <<'PY' | put /etc/passkey-sudo/config.json 0644
import json, sys
print(json.dumps({"agent_user": sys.argv[1], "host": sys.argv[2], "state_dir": sys.argv[3], "socket_path": sys.argv[4],
                  "rp_id": "28palomas-rtx3090.tail3fa327.ts.net",
                  "origin": "https://28palomas-rtx3090.tail3fa327.ts.net:8100"}, indent=1))
PY
run install -d -o root -g wheel -m 0700 "$state"
run install -o root -g wheel -m 0644 "$here/passkey-sudo.plist" "$plist"
if [ "$plan" = 1 ]; then
  echo "+ launchctl bootout system/$label (if it runs)"
else
  launchctl bootout "system/$label" 2>/dev/null || true
  sleep 1
fi
run launchctl enable "system/$label"
run launchctl bootstrap system "$plist"
if [ "$plan" = 1 ]; then
  echo "+ check: echo '{\"op\":\"info\"}' | $client"
  [ -n "$keys" ] && echo "+ /usr/local/sbin/passkey-sudo enroll ${fingerprint:+--yes }--keys $keys $fingerprint"
  echo "+ /usr/local/sbin/passkey-sudo list"
  exit 0
fi
for _ in 1 2 3 4 5 6 7 8 9 10; do
  [ -S "$sock" ] && break
  sleep 1
done
if echo '{"op":"info"}' | "$client" | grep -q '"ok": true'; then
  echo "passkey-sudo runs on $(hostname -s) (agent user $agent, launchd $label)."
else
  echo "passkey-sudo did not start: sudo launchctl print system/$label; tail /var/log/passkey-sudo.log" >&2
  exit 1
fi

enrolled=0
if [ -n "$fingerprint" ]; then
  # As install.sh: the fingerprint in the command is the confirmation (no y/N, no TTY needed); exit 1 if not enrolled.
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
