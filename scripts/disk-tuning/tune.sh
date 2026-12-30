#!/usr/bin/env bash
# Root tuning for the recurring disk stalls on 28palomas (#2660).
# Report: data/files/harness-2/reports/disk-stalls.html
#
# Run as root, one part at a time or all:
#   sudo scripts/disk-tuning/tune.sh status
#   sudo scripts/disk-tuning/tune.sh zswap        # compressed swap cache in RAM: fewer swap writes to the NVMe
#   sudo scripts/disk-tuning/tune.sh dirty        # smaller dirty page limits: smaller writeback bursts
#   sudo scripts/disk-tuning/tune.sh delegate-io  # io controller for user units: per-unit io.stat and IO limits
#   sudo scripts/disk-tuning/tune.sh swappiness [N]   # #2672: vm.swappiness N (default 10): keep anon memory in RAM
#   sudo scripts/disk-tuning/tune.sh swap-size [GIB]  # #2672: make /swap.img GIB GiB (default 8); refuses when unsafe
#   sudo scripts/disk-tuning/tune.sh all          # zswap, dirty, delegate-io, swappiness (not swap-size)
#   sudo scripts/disk-tuning/tune.sh undo         # remove all files that this script added; swap file back to its size
#
# zswap, dirty and swappiness apply at once and after each boot. delegate-io applies after the next start of
# user@1000.service (a reboot); the script does not restart it, because that stops all user units.
# swap-size turns the swap file off (all its pages come back into RAM), makes it again and turns it on. It refuses
# when the swap in use is more than the new size, or more than MemAvailable less SWAP_MARGIN_GIB (4).
set -euo pipefail

SYSCTL=/etc/sysctl.d/60-diskstall-2660.conf
TMPFILES=/etc/tmpfiles.d/zswap-2660.conf
DELEGATE=/etc/systemd/system/user@.service.d/delegate-io-2660.conf
# after 99-swap.conf (vm.swappiness=20), so this value wins at boot
SWAPPINESS=/etc/sysctl.d/99-zz-swappiness-2672.conf
SWAPFILE=/swap.img
SWAP_ORIG=/var/lib/swap-size-2672.orig  # the size of the swap file before swap-size (GiB), for undo
SWAP_MARGIN_GIB=${SWAP_MARGIN_GIB:-4}

need_root() { [ "$(id -u)" -eq 0 ] || { echo "run as root: sudo $0 $*" >&2; exit 1; }; }

status() {
    echo "zswap enabled: $(cat /sys/module/zswap/parameters/enabled) compressor: $(cat /sys/module/zswap/parameters/compressor)" \
         "max_pool_percent: $(cat /sys/module/zswap/parameters/max_pool_percent)"
    sysctl vm.dirty_bytes vm.dirty_background_bytes vm.dirty_ratio vm.dirty_background_ratio vm.swappiness
    echo "user@1000.service controllers: $(cat /sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/cgroup.controllers)"
    swapon --show
    grep -E '^(MemAvailable|SwapTotal|SwapFree):' /proc/meminfo
    for f in "$SYSCTL" "$TMPFILES" "$DELEGATE" "$SWAPPINESS" "$SWAP_ORIG"; do [ -e "$f" ] && echo "present: $f"; done
    return 0
}

kib() { awk -v k="$1:" '$1 == k { print $2 }' /proc/meminfo; }

swappiness() {
    # #2672: 8.1 TB swapped out in 24 days. With a low swappiness the kernel drops file cache before it swaps out
    # the anon memory of services. 0 is not used: then the kernel swaps only at the last moment, in a stall.
    local n="${1:-10}"
    [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -le 200 ] || { echo "swappiness: a number 0..200, not '$n'" >&2; exit 2; }
    printf '# #2672: keep anon memory in RAM (before: %s)\nvm.swappiness = %s\n' \
        "$(cat /proc/sys/vm/swappiness)" "$n" > "$SWAPPINESS"
    sysctl -p "$SWAPPINESS"
}

swap_size() {
    # #2672: a smaller swap file. Refuses when the swap in use does not fit in the new size or in RAM now.
    local gib="${1:-8}"
    [[ "$gib" =~ ^[0-9]+$ ]] && [ "$gib" -ge 1 ] || { echo "swap-size: GiB, a whole number >= 1, not '$gib'" >&2; exit 2; }
    grep -qE "^$SWAPFILE[[:space:]]" /etc/fstab || { echo "swap-size: $SWAPFILE is not in /etc/fstab; no change" >&2; exit 1; }
    local used_kib avail_kib cur_gib new_kib
    used_kib=$(( $(kib SwapTotal) - $(kib SwapFree) ))
    avail_kib=$(kib MemAvailable)
    new_kib=$(( gib * 1024 * 1024 ))
    cur_gib=$(( $(stat -c %s "$SWAPFILE" 2>/dev/null || echo 0) / 1024 / 1024 / 1024 ))
    echo "swap-size: swap used $(( used_kib / 1024 )) MiB, MemAvailable $(( avail_kib / 1024 )) MiB, $SWAPFILE ${cur_gib} GiB -> ${gib} GiB"
    if [ "$used_kib" -gt "$new_kib" ]; then
        echo "swap-size: refused: swap in use ($(( used_kib / 1024 )) MiB) is more than the new size (${gib} GiB)" >&2; exit 1
    fi
    if [ $(( used_kib + SWAP_MARGIN_GIB * 1024 * 1024 )) -gt "$avail_kib" ]; then
        echo "swap-size: refused: swapoff brings $(( used_kib / 1024 )) MiB back into RAM; MemAvailable is" \
             "$(( avail_kib / 1024 )) MiB, it must be that + ${SWAP_MARGIN_GIB} GiB (SWAP_MARGIN_GIB)" >&2; exit 1
    fi
    if [ "$cur_gib" -eq "$gib" ]; then echo "swap-size: $SWAPFILE is ${gib} GiB already"; return 0; fi
    if [ "$gib" -gt "$cur_gib" ]; then
        local free_kib; free_kib=$(df --output=avail -k "$(dirname "$SWAPFILE")" | tail -1)
        [ $(( (gib - cur_gib) * 1024 * 1024 + 10 * 1024 * 1024 )) -le "$free_kib" ] || {
            echo "swap-size: refused: the disk needs $(( gib - cur_gib )) GiB + 10 GiB free" >&2; exit 1; }
    fi
    [ -e "$SWAP_ORIG" ] || echo "$cur_gib" > "$SWAP_ORIG"
    swapoff "$SWAPFILE"
    rm -f "$SWAPFILE"
    fallocate -l "${gib}G" "$SWAPFILE"
    chmod 600 "$SWAPFILE"
    mkswap "$SWAPFILE" >/dev/null
    swapon "$SWAPFILE"
    swapon --show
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
    rm -f "$SYSCTL" "$TMPFILES" "$DELEGATE" "$SWAPPINESS"
    systemctl daemon-reload
    sysctl -w vm.dirty_bytes=0 vm.dirty_background_bytes=0 vm.dirty_ratio=20 vm.dirty_background_ratio=10 >/dev/null
    # the swappiness of 99-swap.conf (20), else the kernel default 60
    sysctl -w vm.swappiness="$(sed -n 's/^vm.swappiness *= *//p' /etc/sysctl.d/99-swap.conf 2>/dev/null | tail -1 | grep . || echo 60)" >/dev/null
    echo N > /sys/module/zswap/parameters/enabled
    echo "undo: files removed, dirty ratios 20/10, swappiness $(cat /proc/sys/vm/swappiness), zswap off (pages in the pool are written back to swap)."
    if [ -e "$SWAP_ORIG" ]; then
        if swap_size "$(cat "$SWAP_ORIG")"; then rm -f "$SWAP_ORIG"; else
            echo "undo: the swap file stays as it is; run 'sudo $0 swap-size $(cat "$SWAP_ORIG")' later" >&2; fi
    fi
}

case "${1:-status}" in
    status) status ;;
    zswap) need_root "$@"; zswap ;;
    dirty) need_root "$@"; dirty ;;
    delegate-io) need_root "$@"; delegate_io ;;
    swappiness) need_root "$@"; swappiness "${2:-10}" ;;
    swap-size) need_root "$@"; swap_size "${2:-8}" ;;
    all) need_root "$@"; zswap; dirty; delegate_io; swappiness 10 ;;
    undo) need_root "$@"; undo ;;
    *) echo "usage: $0 status|zswap|dirty|delegate-io|swappiness [N]|swap-size [GIB]|all|undo" >&2; exit 2 ;;
esac
