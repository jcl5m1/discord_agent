#!/usr/bin/env bash
# Root tuning for the recurring disk stalls on 28palomas (#2660).
# Report: data/files/harness-2/reports/disk-stalls.html
#
# Run as root, one part at a time or all:
#   sudo scripts/disk-tuning/tune.sh status
#   sudo scripts/disk-tuning/tune.sh zswap        # compressed swap cache in RAM: fewer swap writes to the NVMe
#   sudo scripts/disk-tuning/tune.sh dirty        # smaller dirty page limits: smaller writeback bursts
#   sudo scripts/disk-tuning/tune.sh delegate-io  # io controller for user units: per-unit io.stat and IO limits
#   sudo scripts/disk-tuning/tune.sh all
#   sudo scripts/disk-tuning/tune.sh undo         # remove all files that this script added
#
# zswap and dirty apply at once and after each boot. delegate-io applies after the next start of
# user@1000.service (a reboot); the script does not restart it, because that stops all user units.
set -euo pipefail

SYSCTL=/etc/sysctl.d/60-diskstall-2660.conf
TMPFILES=/etc/tmpfiles.d/zswap-2660.conf
DELEGATE=/etc/systemd/system/user@.service.d/delegate-io-2660.conf

need_root() { [ "$(id -u)" -eq 0 ] || { echo "run as root: sudo $0 $*" >&2; exit 1; }; }

status() {
    echo "zswap enabled: $(cat /sys/module/zswap/parameters/enabled) compressor: $(cat /sys/module/zswap/parameters/compressor)" \
         "max_pool_percent: $(cat /sys/module/zswap/parameters/max_pool_percent)"
    sysctl vm.dirty_bytes vm.dirty_background_bytes vm.dirty_ratio vm.dirty_background_ratio vm.swappiness
    echo "user@1000.service controllers: $(cat /sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/cgroup.controllers)"
    swapon --show
    for f in "$SYSCTL" "$TMPFILES" "$DELEGATE"; do [ -e "$f" ] && echo "present: $f"; done
    return 0
}

zswap() {
    # Compressed RAM cache in front of /swap.img. Pages that go out and come back soon stay in RAM.
    # Pool max 20% of RAM (6.4 GB); zstd compresses about 3:1 on typical heaps.
    cat > "$TMPFILES" <<'EOF'
w /sys/module/zswap/parameters/compressor - - - - zstd
w /sys/module/zswap/parameters/max_pool_percent - - - - 20
w /sys/module/zswap/parameters/shrinker_enabled - - - - Y
w /sys/module/zswap/parameters/enabled - - - - Y
EOF
    systemd-tmpfiles --create "$TMPFILES"
    echo "zswap: on ($(cat /sys/module/zswap/parameters/compressor), pool $(cat /sys/module/zswap/parameters/max_pool_percent)%)"
}

dirty() {
    # The defaults (10% / 20% of available RAM) let 1.5-3 GB of dirty pages build up and then flush at full speed.
    # Fixed limits start writeback at 256 MB and throttle writers at 1 GB.
    cat > "$SYSCTL" <<'EOF'
# #2660 disk stalls: smaller writeback bursts on the NVMe
vm.dirty_background_bytes = 268435456
vm.dirty_bytes = 1073741824
EOF
    sysctl -p "$SYSCTL"
}

delegate_io() {
    # The io controller is not delegated below user@1000.service, so io.stat stops at /user.slice
    # and IOReadBandwidthMax / IOWeight on user units have no effect.
    mkdir -p "$(dirname "$DELEGATE")"
    cat > "$DELEGATE" <<'EOF'
[Service]
Delegate=pids memory cpu io
EOF
    systemctl daemon-reload
    echo "delegate-io: written to $DELEGATE; it applies after the next start of user@1000.service (reboot)."
}

undo() {
    rm -f "$SYSCTL" "$TMPFILES" "$DELEGATE"
    systemctl daemon-reload
    sysctl -w vm.dirty_bytes=0 vm.dirty_background_bytes=0 vm.dirty_ratio=20 vm.dirty_background_ratio=10 >/dev/null
    echo N > /sys/module/zswap/parameters/enabled
    echo "undo: files removed, dirty ratios 20/10, zswap off (pages in the pool are written back to swap)."
}

case "${1:-status}" in
    status) status ;;
    zswap) need_root "$@"; zswap ;;
    dirty) need_root "$@"; dirty ;;
    delegate-io) need_root "$@"; delegate_io ;;
    all) need_root "$@"; zswap; dirty; delegate_io ;;
    undo) need_root "$@"; undo ;;
    *) echo "usage: $0 status|zswap|dirty|delegate-io|all|undo" >&2; exit 2 ;;
esac
