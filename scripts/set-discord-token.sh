#!/usr/bin/env bash
# Put a new Discord bot token into .env and restart the bot (#2761).
#
#   scripts/set-discord-token.sh [--no-restart]
#
# Run it in a terminal on each harness machine after "Reset Token" in the Discord Developer Portal.
# It asks for the token with hidden input. The token is never an argument, never printed, and never
# in the process list. The script checks the token with Discord first. If the token is wrong or
# belongs to another bot, nothing changes. It needs no sudo and makes no backup of the old token.
set -euo pipefail
set +x

restart=1
for arg in "$@"; do
  case "$arg" in
    --no-restart) restart=0 ;;
    -h|--help) sed -n '2,9s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"; exit 0 ;;
    # Do not repeat the argument: it can be a token.
    *) echo "error: unknown argument. Use only --no-restart. Never give the token as an argument." >&2; exit 2 ;;
  esac
done

die() { echo "error: $*" >&2; exit 1; }

BOT_UNIT=discord-agent.service  # names as in harness/service.py
WATCHDOG_UNIT=discord-agent-watchdog.service
repo=$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
env_file=$repo/.env
[ -f "$env_file" ] || die "$env_file does not exist. Run setup.sh first."
py=$repo/.venv/bin/python
[ -x "$py" ] || py=$(command -v python3) || die "python3 is not installed."

unset token  # a variable that came from the environment would stay exported
printf 'New Discord bot token (hidden): ' >&2
IFS= read -rs token || true
echo >&2
token=${token//[[:space:]]/}
[ -n "$token" ] || die "no token. Nothing changed."
[[ "$token" =~ ^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$ ]] \
  || die "this is not a Discord bot token (three parts with dots between them). Nothing changed."

# printf is a shell builtin and curl reads the header from stdin: the token is in no command line.
reply=$(printf 'Authorization: Bot %s\n' "$token" \
  | curl -q -sS -m 20 -w '\n%{http_code}' -H @- https://discord.com/api/v10/users/@me) \
  || die "Discord does not answer. Nothing changed."
code=${reply##*$'\n'}
case "$code" in
  200) ;;
  401) die "Discord refused the token (HTTP 401). Nothing changed." ;;
  *) die "Discord answered HTTP $code. Nothing changed." ;;
esac

# First line: the bot's id. Second line: its name.
who=$("$py" -I -c '
import json, sys
d = json.load(sys.stdin)
print(int(d["id"]))
print("".join(c for c in str(d["username"]) if c.isprintable()))
' <<<"${reply%$'\n'*}" 2>/dev/null) || die "Discord gave an answer that is not a bot user. Nothing changed."
new_id=${who%%$'\n'*}
echo "The token is good. Bot: ${who#*$'\n'}"

# The first part of a Discord token is the base64 of the bot's user id.
old_id=$("$py" -I -c '
import base64, re, sys
m = re.search(rb"^[ \t]*DISCORD_BOT_TOKEN[ \t]*=[ \t\"\x27]*([A-Za-z0-9_-]+)\.", open(sys.argv[1], "rb").read(), re.M)
try:
    print(int(base64.urlsafe_b64decode(m[1] + b"=" * (-len(m[1]) % 4))))
except (TypeError, ValueError):
    pass
' "$env_file")
if [ -z "$old_id" ]; then
  echo "note: .env has no token to compare with, so the script did not check that this is the same bot."
elif [ "$old_id" != "$new_id" ]; then
  die "this token belongs to another bot than the token in .env. Nothing changed."
fi

# A new file with mode 600, then a rename: .env is never half written. All other lines stay as they are.
printf '%s' "$token" | "$py" -I -c '
import os, re, sys, tempfile
path = os.path.realpath(sys.argv[1])
new = b"DISCORD_BOT_TOKEN=" + sys.stdin.buffer.read()
out, done = [], False
with open(path, "rb") as f:
    lines = f.read().splitlines(keepends=True)
for line in lines:
    if re.match(rb"\s*DISCORD_BOT_TOKEN\s*=", line):
        if done:
            continue
        line, done = new + line[len(line.rstrip(b"\r\n")):], True
    out.append(line)
if not done:
    if out and not out[-1].endswith(b"\n"):
        out.append(b"\n")
    out.append(new + b"\n")
fd, tmp = tempfile.mkstemp(prefix=".env.", dir=os.path.dirname(path))  # mkstemp: mode 600
try:
    with os.fdopen(fd, "wb") as f:
        f.write(b"".join(out))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
except BaseException:
    os.unlink(tmp)
    raise
' "$env_file" || die "could not write $env_file. The old file is still there."
unset token
echo "Wrote the new token to $env_file (mode 600)."

if [ "$restart" = 0 ]; then
  echo "No restart (--no-restart). The bot uses the new token after its next restart."
  exit 0
fi
if ! command -v systemctl >/dev/null || ! systemctl --user cat "$BOT_UNIT" >/dev/null 2>&1; then
  echo "There is no user unit $BOT_UNIT on this machine. Restart the harness by hand."
  exit 0
fi
echo "Restarting $BOT_UNIT and $WATCHDOG_UNIT ..."
systemctl --user restart "$BOT_UNIT" "$WATCHDOG_UNIT" || die "the restart failed. See: journalctl --user -u $BOT_UNIT"
sleep 8  # a bot with a login error stops in the first seconds
bad=0
for unit in "$BOT_UNIT" "$WATCHDOG_UNIT"; do
  state=$(systemctl --user is-active "$unit" || true)
  echo "$unit: $state"
  [ "$state" = active ] || bad=1
done
[ "$bad" = 0 ] || die "a unit is not active. See: journalctl --user -u $BOT_UNIT"
