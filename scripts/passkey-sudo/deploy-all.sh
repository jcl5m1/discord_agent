#!/bin/bash
# Passkey sudo (#2674, #2650): install or update the helper on every available Linux or macOS host, with one command.
#
#   bash deploy-all.sh [--dry-run] [--enroll FINGERPRINT] [HOST ...]
#
# Run it as the agent user (not with sudo) on the machine of the dashboard. It probes the hosts of
# ~/.ssh/config and the tailnet hosts over ssh, skips hosts that do not answer, are not Linux or macOS, or already run
# the current helper with your passkey, and installs on the others (this machine: install.sh; another host:
# deploy.sh). sudo asks for the password of each such machine once. See deploy_all.py.
set -euo pipefail
# $0, not BASH_SOURCE: passkey sudo runs a root-owned copy of a script with $0 set to the original path.
here=$(cd "$(dirname "$0")" && pwd)
exec /usr/bin/python3 -I "$here/deploy_all.py" --repo "$(cd "$here/../.." && pwd)" "$@"
