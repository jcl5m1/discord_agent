#!/usr/bin/env bash
# One root run for the safe, reversible tuning of 28palomas (work item 2690). It replaces the separate asks of
# #2660 (zswap, dirty limits, io delegation), #2672 (swappiness 10) and #2675 (journald 1G, old snap revisions).
#
#   sudo bash /home/jcl5m1/github/jcl5m1/discord_agent/scripts/disk-tuning/apply-recommended.sh          # apply
#   sudo bash /home/jcl5m1/github/jcl5m1/discord_agent/scripts/disk-tuning/apply-recommended.sh status   # show
#   sudo bash /home/jcl5m1/github/jcl5m1/discord_agent/scripts/disk-tuning/apply-recommended.sh undo     # revert
#
# What "apply" does (each step is idempotent: a second run changes nothing more):
#   1. zswap on: zstd, pool max 20 % of RAM (tune.sh zswap). Fewer swap writes to the NVMe.
#   2. Dirty page limits: writeback starts at 256 MB, writers wait at 1 GB (tune.sh dirty). Smaller write bursts.
#   3. vm.swappiness 20 -> 10 (tune.sh swappiness 10). The kernel drops file cache before it swaps out services.
#   4. io controller delegated to user@.service (tune.sh delegate-io). It applies after the next reboot only.
#   5. journald: at most 1 GB on disk (drop-in SystemMaxUse=1G), and a vacuum to 1 GB now (about 3 GB freed).
#      The 90-day maximum of placeframe #1697 (60-pf-log-retention.conf) stays.
#   6. snap: the disabled (old) revisions removed (about 3.7 GB), and refresh.retain=2 (keep 2 revisions).
# Not done here: the swap file size (#2672 swap-size 8): it needs swap use below 8 GB first; tune.sh refuses it now.
#
# undo: steps 1-5 back to the values before (files removed, sysctl values reset, zswap off, journald drop-in
# removed, refresh.retain back to its earlier value). The deleted journal entries and snap revisions do not come
# back: they are old copies that snap and journald do not use.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
TUNE="$HERE/tune.sh"
JOURNALD=/etc/systemd/journald.conf.d/70-size-2690.conf
STATE=/var/lib/apply-recommended-2690
SYSCTL=/etc/sysctl.d/60-diskstall-2660.conf
TMPFILES=/etc/tmpfiles.d/zswap-2660.conf
DELEGATE=/etc/systemd/system/user@.service.d/delegate-io-2660.conf
SWAPPINESS=/etc/sysctl.d/99-zz-swappiness-2672.conf

need_root() { [ "$(id -u)" -eq 0 ] || { echo "run as root: sudo bash $0 ${1:-}" >&2; exit 1; }; }
say() { echo "apply-recommended: $*"; }

status() {
    bash "$TUNE" status
    journalctl --disk-usage
    [ -e "$JOURNALD" ] && echo "present: $JOURNALD"
    echo "snap refresh.retain: $(snap get system refresh.retain 2>/dev/null || echo default)"
    echo "disabled snap revisions: $(snap list --all 2>/dev/null | awk '/disabled/ {n++} END {print n+0}')"
    return 0
}

journald_size() {
    mkdir -p "$(dirname "$JOURNALD")"
    local want; want=$'# #2690 (#2675): the journal keeps at most 1 GB on disk\n[Journal]\nSystemMaxUse=1G'
    if [ "$(cat "$JOURNALD" 2>/dev/null)" != "$want" ]; then
        printf '%s\n' "$want" > "$JOURNALD"
        systemctl try-reload-or-restart systemd-journald
    fi
    journalctl --vacuum-size=1G
    say "journald: $(journalctl --disk-usage)"
}

snaps() {
    command -v snap >/dev/null || { say "snap: not installed; skipped"; return 0; }
    mkdir -p "$STATE"
    [ -e "$STATE/refresh.retain" ] || { snap get system refresh.retain 2>/dev/null || echo default; } > "$STATE/refresh.retain"
    snap set system refresh.retain=2
    local name rev
    # snap list --all: Name Version Rev Tracking Publisher Notes; "disabled" in Notes is an old, unused revision
    snap list --all | awk 'NR > 1 && /disabled/ {print $1, $3}' | while read -r name rev; do
        say "snap remove $name --revision $rev"
        snap remove "$name" --revision "$rev" || say "snap remove $name --revision $rev failed; it stays"
    done
}

apply() {
    bash "$TUNE" zswap
    bash "$TUNE" dirty
    bash "$TUNE" swappiness 10
    bash "$TUNE" delegate-io
    journald_size
    snaps
    say "done. Undo: sudo bash $0 undo"
}

undo() {
    rm -f "$SYSCTL" "$TMPFILES" "$DELEGATE" "$SWAPPINESS"
    systemctl daemon-reload
    sysctl -w vm.dirty_bytes=0 vm.dirty_background_bytes=0 vm.dirty_ratio=20 vm.dirty_background_ratio=10 >/dev/null
    sysctl -w vm.swappiness="$(sed -n 's/^vm.swappiness *= *//p' /etc/sysctl.d/99-swap.conf 2>/dev/null | tail -1 | grep . || echo 60)" >/dev/null
    echo N > /sys/module/zswap/parameters/enabled
    if [ -e "$JOURNALD" ]; then rm -f "$JOURNALD"; systemctl try-reload-or-restart systemd-journald; fi
    if [ -e "$STATE/refresh.retain" ] && command -v snap >/dev/null; then
        local r; r="$(cat "$STATE/refresh.retain")"
        if [ "$r" = "default" ] || [ -z "$r" ]; then snap unset system refresh.retain; else snap set system refresh.retain="$r"; fi
        rm -f "$STATE/refresh.retain"
    fi
    say "undo: zswap off, dirty ratios 20/10, swappiness $(cat /proc/sys/vm/swappiness), io delegation removed" \
        "(after reboot), journald size limit removed, snap refresh.retain restored."
}

case "${1:-apply}" in
    apply) need_root apply; apply ;;
    status) status ;;
    undo) need_root undo; undo ;;
    *) echo "usage: sudo bash $0 [apply|status|undo]" >&2; exit 2 ;;
esac
