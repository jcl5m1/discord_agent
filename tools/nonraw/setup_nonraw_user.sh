#!/usr/bin/env bash
# setup_nonraw_user.sh: make the OS user for the non-raw AI providers (kimi, muse) of the harness (#1431).
#
# Placeframe's rule: raw imagery only on trusted hosts and providers (placeframe #1427). This script makes
# that rule an OS wall on this machine: the harness starts kimi and muse as the user pfnonraw, which cannot
# read raw data, credentials or the harness's data. See README "Non-raw providers (#1431)".
#
#   sudo bash tools/nonraw/setup_nonraw_user.sh [options]
#   bash tools/nonraw/setup_nonraw_user.sh --dry-run      (no root needed; changes nothing)
#
# Options:
#   --user NAME          the non-raw user (default pfnonraw)
#   --owner NAME         the harness user (default: $SUDO_USER, else jcl5m1)
#   --harness DIR        the harness checkout (default: the checkout of this script)
#   --grant DIR          also let the non-raw user read and write DIR (a repo it works in). Repeatable.
#                        Refused when DIR holds or is inside a forbidden path, or holds image or video files
#                        (then add --allow-media after you checked them).
#   --allow-media        see --grant
#   --recopy-keys        copy the kimi/muse sign-in files again (default: only when missing)
#   --no-firewall        do not install the loopback/LAN firewall for the user
#   --worklog-port N     the harness worklog API port the user may reach (default 8091)
#   --dry-run            print what it would do; change nothing
#
# It is idempotent: a second run changes only what is missing or different. It prints each step and
# never prints a secret (sign-in files are copied file to file, by name only).
set -euo pipefail

NR_USER=pfnonraw
OWNER="${SUDO_USER:-jcl5m1}"
[[ "$OWNER" == root ]] && OWNER=jcl5m1
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HARNESS="$(cd "$HERE/../.." && pwd)"
GRANTS=()
ALLOW_MEDIA=0
RECOPY=0
FIREWALL=1
WL_PORT=8091
DRY=0

die() { echo "ERROR: $*" >&2; exit 1; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) NR_USER="$2"; shift 2 ;;
    --owner) OWNER="$2"; shift 2 ;;
    --harness) HARNESS="$(cd "$2" && pwd)"; shift 2 ;;
    --grant) g="$(realpath -e "$2")" || die "--grant $2: no such folder"; GRANTS+=("$g"); shift 2 ;;
    --allow-media) ALLOW_MEDIA=1; shift ;;
    --recopy-keys) RECOPY=1; shift ;;
    --no-firewall) FIREWALL=0; shift ;;
    --worklog-port) WL_PORT="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
[[ "$NR_USER" =~ ^[a-z][a-z0-9_-]{2,30}$ ]] || die "bad --user $NR_USER"
[[ "$WL_PORT" =~ ^[0-9]{2,5}$ ]] || die "bad --worklog-port $WL_PORT"
if [[ $DRY -eq 0 && $EUID -ne 0 ]]; then
  die "run as root: sudo bash $0 (or --dry-run to see the steps)"
fi
OWNER_HOME="$(getent passwd "$OWNER" | cut -d: -f6)"
[[ -n "$OWNER_HOME" && -d "$OWNER_HOME" ]] || die "no home for the harness user $OWNER"
NR_HOME="/home/$NR_USER"
LAUNCHER=/usr/local/libexec/pfnonraw-launch
LIBDIR=/usr/local/lib/pfnonraw
CONFDIR=/etc/pfnonraw
SUDOERS=/etc/sudoers.d/pfnonraw
FW_UNIT=/etc/systemd/system/pfnonraw-firewall.service

umask 022  # sudo keeps a strict umask (077): install -D then made /etc/pfnonraw mode 700 (12-13 "checks failed")

step() { echo; echo "== $*"; }
run() {  # print a command, then run it (not in a dry run)
  echo "+ $*"
  if [[ $DRY -eq 0 ]]; then "$@"; fi
}
write_file() {  # write_file PATH MODE: stdin to PATH (root-owned), only when different
  local path="$1" mode="$2" tmp
  tmp="$(mktemp)"
  cat > "$tmp"
  if [[ -f "$path" ]] && cmp -s "$tmp" "$path"; then
    echo "  unchanged: $path"
  else
    echo "+ write $path (mode $mode)"
    if [[ $DRY -eq 1 ]]; then sed 's/^/    | /' "$tmp"; fi
    if [[ $DRY -eq 0 ]]; then install -o root -g root -m "$mode" -D "$tmp" "$path"; fi
  fi
  rm -f "$tmp"
}

echo "Non-raw provider user setup (#1431)$([[ $DRY -eq 1 ]] && echo ' - DRY RUN: nothing changes')"
echo "  non-raw user: $NR_USER   harness user: $OWNER ($OWNER_HOME)   harness: $HARNESS"

# ---------------------------------------------------------------- forbidden paths
# What the non-raw user must never read. Each existing one gets a deny ACL entry for the user (also when it
# is world-readable), and the launcher refuses to start a CLI when the user can read one of them.
FORBIDDEN=(
  "$OWNER_HOME"
  "$OWNER_HOME/.config" "$OWNER_HOME/.config/placeframe" "$OWNER_HOME/.ssh" "$OWNER_HOME/.cache"
  "$OWNER_HOME/.cache/huggingface" "$OWNER_HOME/.kimi-code" "$OWNER_HOME/.claude" "$OWNER_HOME/.local"
  "$OWNER_HOME/.aws" "$OWNER_HOME/.docker" "$OWNER_HOME/.gnupg" "$OWNER_HOME/.netrc"
  "$OWNER_HOME/.git-credentials" "$OWNER_HOME/.sky" "$OWNER_HOME/.vast_api_key"
  "$OWNER_HOME/pf_data" "$OWNER_HOME/pf_fleet"
  "$HARNESS/data" "$HARNESS/.env"
  "$OWNER_HOME/github/jcl5m1/discord_agent/data" "$OWNER_HOME/github/jcl5m1/discord_agent/.env"
  /mnt /media
)
# Groups the user must not be in (the harness user's group; docker and lxd are root-equivalent).
FORBIDDEN_GROUPS=("$(id -gn "$OWNER")" docker lxd sudo adm)

step "0. root-owned folders, readable by all (mode 755)"
for d in "$CONFDIR" "$LIBDIR" "$LIBDIR/bin"; do run install -d -o root -g root -m 755 "$d"; done

step "1. the user $NR_USER (system user, own home, no extra groups, no login shell)"
if id "$NR_USER" >/dev/null 2>&1; then
  echo "  exists: $(id "$NR_USER")"
else
  run useradd --system --create-home --home-dir "$NR_HOME" --shell /usr/sbin/nologin --user-group "$NR_USER"
fi
if id "$NR_USER" >/dev/null 2>&1 && [[ "$(id -G "$NR_USER" | wc -w)" -gt 1 ]]; then
  run usermod -G "" "$NR_USER"
fi
run install -d -o "$NR_USER" -g "$NR_USER" -m 700 "$NR_HOME"

step "2. deny ACLs on the forbidden paths"
for p in "${FORBIDDEN[@]}"; do
  if [[ -e "$p" ]]; then
    if [[ "$p" == "$OWNER_HOME" && ${#GRANTS[@]} -gt 0 ]]; then
      run setfacl -m "u:$NR_USER:--x" "$p"  # pass through only, to reach the granted folders; no listing
    else
      run setfacl -m "u:$NR_USER:---" "$p"
    fi
  else
    echo "  not present (still checked by the launcher): $p"
  fi
done

step "3. granted work folders (${#GRANTS[@]})"
for g in "${GRANTS[@]}"; do
  for p in "${FORBIDDEN[@]}"; do
    [[ "$p" == "$OWNER_HOME" ]] && continue
    if [[ "$g" == "$p" || "$g" == "$p"/* || "$p" == "$g"/* ]]; then
      die "--grant $g: overlaps the forbidden path $p"
    fi
  done
  media="$(find "$g" -xdev \( -name .git -o -name node_modules -o -name .venv \) -prune -o -type f \
    \( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.png' -o -iname '*.insv' -o -iname '*.insp' \
       -o -iname '*.mp4' -o -iname '*.mov' -o -iname '*.dng' -o -iname '*.heic' \) -print 2>/dev/null | wc -l)"
  echo "  $g: $media image/video files"
  if [[ "$media" -gt 0 && $ALLOW_MEDIA -eq 0 ]]; then
    die "--grant $g holds $media image/video files; check that none is raw data, then add --allow-media"
  fi
  # Pass-through (x) on each parent folder the user cannot pass yet.
  d="$(dirname "$g")"
  while [[ "$d" != "/" ]]; do
    if ! sudo -n -u "$NR_USER" test -x "$d" 2>/dev/null || [[ "$d" == "$OWNER_HOME" ]]; then
      run setfacl -m "u:$NR_USER:--x" "$d"
    fi
    d="$(dirname "$d")"
  done
  run setfacl -R -m "u:$NR_USER:rwX" "$g"
  # New files: readable and writable by both users.
  run find "$g" -xdev -type d -exec setfacl -d -m "u:$NR_USER:rwX,u:$OWNER:rwX" {} +
  # Secret-like files and git hooks/config (code the harness user would run): no write, secrets no read.
  run find "$g" -xdev \( -name node_modules -o -name .venv \) -prune -o -type f \( -name '.env' -o -name '.env.*' \
    -o -iname '*.pem' -o -iname '*.key' -o -name 'id_*' -o -iname '*token*' -o -iname '*credential*' \
    -o -iname '*secret*' \) -exec setfacl -m "u:$NR_USER:---" {} +
  run find "$g" -xdev -path '*/.git/hooks' -prune -exec setfacl -R -m "u:$NR_USER:r-X" {} +
  run find "$g" -xdev -path '*/.git/config' -exec setfacl -m "u:$NR_USER:r--" {} +
done

step "4. the CLIs: the user's own copies (kimi, muse)"
# The folders first, owned by the user: install -D makes missing parents root-owned, and the first run
# (umask 077) left them mode 700, so the user could not start its CLIs (12-15).
for d in "$NR_HOME/.kimi-code" "$NR_HOME/.kimi-code/bin" "$NR_HOME/.local" "$NR_HOME/.local/bin"; do
  run install -d -o "$NR_USER" -g "$NR_USER" -m 700 "$d"
done
KIMI_SRC="$OWNER_HOME/.kimi-code/bin/kimi"
MUSE_SRC="$OWNER_HOME/.local/bin/muse"
CLIS_JSON="{}"
if [[ -x "$KIMI_SRC" ]]; then
  run install -o "$NR_USER" -g "$NR_USER" -m 755 -D "$KIMI_SRC" "$NR_HOME/.kimi-code/bin/kimi"
  CLIS_JSON="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); d["kimi"]=sys.argv[2]; print(json.dumps(d))' \
    "$CLIS_JSON" "$NR_HOME/.kimi-code/bin/kimi")"
else
  echo "  kimi not found at $KIMI_SRC: skipped"
fi
if [[ -x "$MUSE_SRC" ]]; then
  run install -o "$NR_USER" -g "$NR_USER" -m 755 -D "$MUSE_SRC" "$NR_HOME/.local/bin/muse"
  CLIS_JSON="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); d["muse"]=sys.argv[2]; print(json.dumps(d))' \
    "$CLIS_JSON" "$NR_HOME/.local/bin/muse")"
else
  echo "  muse not found at $MUSE_SRC: skipped"
fi

step "5. provider sign-in files: ONLY kimi and muse, mode 600, owned by $NR_USER (names only, no content)"
copy_key() {  # copy_key SRC DST
  local src="$1" dst="$2"
  if [[ ! -f "$src" ]]; then echo "  not present: $src"; return; fi
  if [[ -f "$dst" && $RECOPY -eq 0 ]]; then echo "  kept (exists): $dst"; return; fi
  run install -o "$NR_USER" -g "$NR_USER" -m 600 -D "$src" "$dst"
}
for d in "$NR_HOME/.kimi-code" "$NR_HOME/.kimi-code/credentials" "$NR_HOME/.config" "$NR_HOME/.config/muse"; do
  run install -d -o "$NR_USER" -g "$NR_USER" -m 700 "$d"
done
copy_key "$OWNER_HOME/.kimi-code/config.toml" "$NR_HOME/.kimi-code/config.toml"
copy_key "$OWNER_HOME/.kimi-code/credentials/kimi-code.json" "$NR_HOME/.kimi-code/credentials/kimi-code.json"
copy_key "$OWNER_HOME/.kimi-code/device_id" "$NR_HOME/.kimi-code/device_id"
copy_key "$OWNER_HOME/.config/muse/auth.json" "$NR_HOME/.config/muse/auth.json"
copy_key "$OWNER_HOME/.config/muse/settings.json" "$NR_HOME/.config/muse/settings.json"

step "6. wl for the user (its token comes per session from the harness; it works for wl only)"
run install -o root -g root -m 755 -D "$HARNESS/bin/wl" "$LIBDIR/bin/wl"

step "7. the launcher and its config (root-owned)"
run install -o root -g root -m 755 -D "$HERE/pfnonraw-launch" "$LAUNCHER"
FORBIDDEN_GIDS=()
for grp in "${FORBIDDEN_GROUPS[@]}"; do
  gid="$(getent group "$grp" | cut -d: -f3)"
  [[ -n "$gid" ]] && FORBIDDEN_GIDS+=("$gid")
done
# The launcher probes these as the user: every forbidden path except the home (passable when grants exist).
python3 - "$NR_USER" "$CLIS_JSON" "${#FORBIDDEN_GIDS[@]}" "${FORBIDDEN_GIDS[@]}" "$OWNER_HOME" "${FORBIDDEN[@]}" <<'PY' \
  | write_file "$CONFDIR/launch.json" 644
import json, sys
user, clis, n = sys.argv[1], json.loads(sys.argv[2]), int(sys.argv[3])
gids = [int(g) for g in sys.argv[4:4 + n]]
home, paths = sys.argv[4 + n], sys.argv[5 + n:]
probe = [p for p in paths if p != home] + [home + "/pf_data", home + "/.config/placeframe", home + "/.ssh"]
print(json.dumps({"user": user, "clis": clis, "forbidden_gids": sorted(set(gids)),
                  "forbidden": sorted(set(probe))}, indent=1))
PY

step "8. sudoers: $OWNER may run only the launcher, as $NR_USER, without a password"
SUDO_TMP="$(mktemp)"
cat > "$SUDO_TMP" <<EOF
# #1431 (discord_agent tools/nonraw/setup_nonraw_user.sh): the harness user runs the non-raw AI providers
# (kimi, muse) as $NR_USER, only through this root-owned launcher.
$OWNER ALL=($NR_USER) NOPASSWD: $LAUNCHER
EOF
echo "  rule: $OWNER ALL=($NR_USER) NOPASSWD: $LAUNCHER"
echo "+ visudo -c -f <new drop-in>"
if visudo -c -f "$SUDO_TMP"; then
  write_file "$SUDOERS" 440 < "$SUDO_TMP"
  if [[ $DRY -eq 0 ]]; then visudo -c >/dev/null || { rm -f "$SUDOERS"; die "visudo -c failed with the drop-in; removed it"; }; fi
elif [[ $DRY -eq 1 ]]; then
  echo "  (dry run: visudo could not check the file as this user; it runs again as root)"
else
  rm -f "$SUDO_TMP"; die "visudo rejected the drop-in; nothing installed"
fi
rm -f "$SUDO_TMP"

step "9. firewall: $NR_USER reaches no loopback or LAN service except DNS and the worklog port $WL_PORT"
if [[ $FIREWALL -eq 1 ]]; then
  NR_UID="$(id -u "$NR_USER" 2>/dev/null || echo 0)"
  [[ $DRY -eq 1 && "$NR_UID" == 0 ]] && NR_UID=999
  write_file "$CONFDIR/firewall.nft" 644 <<EOF
# #1431: the non-raw user (uid $NR_UID) gets no loopback or LAN services (object stores, databases, tunnels,
# file servers); only DNS and the harness worklog API. Replies on connections that others open to it (the
# harness asks kimi web for usage) pass. The internet stays open (provider APIs, git).
# Only packets from a socket of this user go to the chain "nonraw". Do not write "meta skuid != uid accept":
# a kernel packet (IPv6 neighbor advert, TCP reset) has no user socket, so that match fails and the packet
# goes on to the reject rules. Then the router cannot find this host on IPv6 (placeframe #1628).
table inet pfnonraw
delete table inet pfnonraw
table inet pfnonraw {
  chain output {
    type filter hook output priority 0; policy accept;
    meta skuid $NR_UID jump nonraw
  }
  chain nonraw {
    ct state established,related accept
    ip daddr 127.0.0.53 udp dport 53 accept
    ip daddr 127.0.0.53 tcp dport 53 accept
    ip daddr 127.0.0.1 tcp dport $WL_PORT accept
    ip daddr { 127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10, 169.254.0.0/16 } reject
    ip6 daddr { ::1, fc00::/7, fe80::/10 } reject
  }
}
EOF
  write_file "$FW_UNIT" 644 <<EOF
[Unit]
Description=Firewall for the non-raw AI provider user $NR_USER (#1431)
After=network-pre.target
Before=network.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f $CONFDIR/firewall.nft
ExecStop=/usr/sbin/nft delete table inet pfnonraw

[Install]
WantedBy=multi-user.target
EOF
  run nft -c -f "$CONFDIR/firewall.nft"
  run systemctl daemon-reload
  run systemctl enable pfnonraw-firewall.service
  run systemctl restart pfnonraw-firewall.service
else
  echo "  skipped (--no-firewall)"
fi

step "10. check as $NR_USER"
if [[ $DRY -eq 1 ]]; then
  echo "  (dry run: skipped)"
else
  fail=0
  for p in "${FORBIDDEN[@]}" "$OWNER_HOME/.config/placeframe" "$OWNER_HOME/.ssh" "$OWNER_HOME/pf_data"; do
    [[ -e "$p" ]] || continue
    if [[ "$p" == "$OWNER_HOME" && ${#GRANTS[@]} -gt 0 ]]; then continue; fi
    if sudo -n -u "$NR_USER" test -r "$p" 2>/dev/null; then echo "  FAIL: $NR_USER can read $p"; fail=1; fi
  done
  if sudo -u "$OWNER" sudo -n -u "$NR_USER" "$LAUNCHER" check; then :; else echo "  FAIL: launcher check"; fail=1; fi
  if [[ $FIREWALL -eq 1 ]]; then
    # A loopback service that listens now (not DNS, not the worklog port): the user must not connect to it.
    port="$(ss -Hltn 2>/dev/null | awk '{print $4}' | sed -n 's/^127\.0\.0\.1:\([0-9]*\)$/\1/p' \
      | grep -vxE "53|$WL_PORT" | head -1)"
    if [[ -n "$port" ]]; then
      if sudo -n -u "$NR_USER" timeout 3 bash -c "exec 3<>/dev/tcp/127.0.0.1/$port" 2>/dev/null; then
        echo "  FAIL: $NR_USER can connect to 127.0.0.1:$port (firewall)"; fail=1
      else
        echo "  OK: $NR_USER cannot connect to 127.0.0.1:$port"
      fi
    fi
    if sudo -n -u "$NR_USER" curl -sS -m8 -o /dev/null https://api.kimi.com/ 2>/dev/null; then
      echo "  OK: $NR_USER reaches https://api.kimi.com"
    else
      echo "  WARN: $NR_USER cannot reach https://api.kimi.com (no internet, or the firewall is too strict)"
    fi
  fi
  if [[ $fail -ne 0 ]]; then die "checks failed (see FAIL lines)"; fi
  echo "  OK: $NR_USER cannot read the forbidden paths; the launcher check passes"
fi

step "done"
echo "Next: the harness turns this on with NONRAW_USER=$NR_USER in $HARNESS/.env, at its next restart."
echo "Without that line nothing changes. Check list: README section 'Non-raw providers (#1431)'."
