#!/bin/bash
# macnode: the guard for agent jobs on the user's MacBook (pf-mac). Work item 2587.
#
# User rule (12-30): agents can use the MacBook for iOS builds, compute and configuration only when it is
# plugged in and not on the phone hotspot (johnnyFi), and at least 1 GB of physical RAM must stay available.
# Pressure profile "compute-bound" (work item 2676, user 12-30: the same profile on every compute node; Linux nodes:
# harness/pressure.py): macOS has no PSI, so a job also pauses while the macOS memory pressure level is warn or
# critical (kern.memorystatus_vm_pressure_level >= 2) or swap in + out is over 20 MB/s, and resumes when the level is
# normal and swap is under 5 MB/s, after at least 120 s. A pressure pause does not stop the job (no COND_GRACE).
#
#   macnode check [--mem-mb N]          exit 0 only if the Mac is usable now (and N MB more RAM fits)
#   macnode run [--mem-mb N] -- cmd...  check, then run cmd and watch it every 5 s (pause, resume, stop)
#
# Deployed to ~/agent-work/bin/macnode. bash 3.2 (the macOS /bin/bash), no installs, no sudo.
# It sends signals only to the process group of the job that it started.
#
# Exit codes: the job's code for `run`; 75 when the check fails; 2 for a usage error.
# Test overrides (do not use for real jobs): MACNODE_MIN_MB, MACNODE_RESUME_MB, MACNODE_INTERVAL,
# MACNODE_LOW_GRACE, MACNODE_COND_GRACE, MACNODE_SWAP_MAX_MB, MACNODE_SWAP_RESUME_MB, MACNODE_MIN_PAUSE,
# MACNODE_FAKE_PRESSURE (a file; its first line is a fake "level swap_MB/s", e.g. "4 0"), MACNODE_FAKE_FILE (if this file exists, its first line is a fake
# condition failure such as "on battery power", or "avail N" for a fake available RAM of N MB).

MIN_MB=${MACNODE_MIN_MB:-1024}          # available RAM must stay at or above this
RESUME_MB=${MACNODE_RESUME_MB:-1536}    # resume a job paused for RAM at or above this
INTERVAL=${MACNODE_INTERVAL:-5}         # seconds between checks during `run`
LOW_GRACE=${MACNODE_LOW_GRACE:-120}     # stop a job when RAM stays below MIN_MB this long (s)
COND_GRACE=${MACNODE_COND_GRACE:-600}   # stop a job paused this long for any reason (s)
SWAP_MAX_MB=${MACNODE_SWAP_MAX_MB:-20}       # work item 2676: pause above this swap in + out (MB/s)
SWAP_RESUME_MB=${MACNODE_SWAP_RESUME_MB:-5}  # resume below this
MIN_PAUSE=${MACNODE_MIN_PAUSE:-120}          # a pressure pause lasts at least this long (s)
HOTSPOT_SSID=johnnyFi
EX_UNUSABLE=75

say() { echo "macnode: $*" >&2; }

# Available RAM in MB: (free + inactive + speculative + purgeable pages) * page size, from vm_stat.
# memory_pressure -Q ("free percentage", kern.memorystatus_level) also counts compressible memory, so it
# shows more; this value is the conservative one.
avail_mb() {
    if [ -n "$MACNODE_FAKE_FILE" ] && [ -f "$MACNODE_FAKE_FILE" ]; then
        case $(head -1 "$MACNODE_FAKE_FILE") in "avail "*) head -1 "$MACNODE_FAKE_FILE" | cut -d' ' -f2; return ;; esac
    fi
    vm_stat | awk '
        /page size of/ { for (i = 1; i <= NF; i++) if ($i == "of") ps = $(i + 1) }
        /^Pages free:/ || /^Pages inactive:/ || /^Pages speculative:/ || /^Pages purgeable:/ {
            v = $NF; sub(/\./, "", v); pages += v }
        END { if (ps == "") ps = 16384; printf "%d\n", pages * ps / 1048576 }'
}

# work item 2676: the macOS memory pressure level (1 normal, 2 warn, 4 critical) and the swapped pages (in + out).
pressure_level() {
    if [ -n "$MACNODE_FAKE_PRESSURE" ] && [ -f "$MACNODE_FAKE_PRESSURE" ]; then
        head -1 "$MACNODE_FAKE_PRESSURE" | cut -d' ' -f1; return
    fi
    sysctl -n kern.memorystatus_vm_pressure_level 2>/dev/null || echo 1
}

swap_bytes() {  # swapins + swapouts, in bytes
    vm_stat | awk '
        /page size of/ { for (i = 1; i <= NF; i++) if ($i == "of") ps = $(i + 1) }
        /^Swapins:/ || /^Swapouts:/ { v = $NF; sub(/\./, "", v); n += v }
        END { if (ps == "") ps = 16384; printf "%.0f\n", n * ps }'
}

SWAP_PREV=""; SWAP_T=""
swap_rate() {  # MB/s since the previous call (0 at the first call)
    local now b rate=0
    if [ -n "$MACNODE_FAKE_PRESSURE" ] && [ -f "$MACNODE_FAKE_PRESSURE" ]; then
        head -1 "$MACNODE_FAKE_PRESSURE" | cut -d' ' -f2; return
    fi
    now=$(date +%s); b=$(swap_bytes)
    if [ -n "$SWAP_PREV" ] && [ "$now" -gt "$SWAP_T" ]; then
        rate=$(( (b - SWAP_PREV) / (now - SWAP_T) / 1000000 ))
    fi
    SWAP_PREV=$b; SWAP_T=$now
    echo "$rate"
}

on_ac() {
    pmset -g ps 2>/dev/null | head -1 | grep -q "'AC Power'"
}

# Prints the reason and returns 0 if the Mac is on the phone hotspot (or a tethered phone).
# An iPhone Personal Hotspot always gives 172.20.10.2-14/28 with router 172.20.10.1. The SSID is redacted
# for this user (location privacy), so it is only an extra check when macOS shows it.
on_hotspot() {
    local ifs i addr router port ssid
    # Interfaces with an IPv4 address (not loopback or tunnels such as Tailscale utun).
    ifs=$(ifconfig -l 2>/dev/null)
    for i in $ifs; do
        case $i in lo*|utun*|ipsec*|gif*|stf*|awdl*|llw*|anpi*) continue ;; esac
        addr=$(ipconfig getifaddr "$i" 2>/dev/null)
        [ -n "$addr" ] || continue
        case $addr in
            172.20.10.[0-9]|172.20.10.1[0-5])
                echo "on the phone hotspot ($i has $addr)"; return 0 ;;
        esac
        router=$(ipconfig getoption "$i" router 2>/dev/null)
        if [ "$router" = "172.20.10.1" ]; then
            echo "on the phone hotspot ($i router $router)"; return 0
        fi
        port=$(networksetup -listallhardwareports 2>/dev/null |
               awk -v d="$i" '/^Hardware Port:/ { sub(/^Hardware Port: /, ""); p = $0 } $0 == "Device: " d { print p }')
        case $port in
            *iPhone*|*iPad*|*"Bluetooth PAN"*)
                echo "tethered to a phone ($i: $port)"; return 0 ;;
        esac
    done
    ssid=$(ipconfig getsummary en0 2>/dev/null | awk -F' : ' '$1 ~ /^ *SSID$/ { print $2; exit }')
    if [ "$ssid" = "$HOTSPOT_SSID" ]; then
        echo "on the phone hotspot (Wi-Fi $ssid)"; return 0
    fi
    return 1
}

# Prints the reason and returns 1 if power or network forbid jobs now; returns 0 if they are OK.
conditions_ok() {
    local why
    if [ -n "$MACNODE_FAKE_FILE" ] && [ -f "$MACNODE_FAKE_FILE" ]; then
        why=$(head -1 "$MACNODE_FAKE_FILE")
        case $why in "avail "*) why="" ;; esac
    fi
    if [ -n "$why" ]; then
        echo "${why:-fake condition failure}"; return 1
    fi
    if ! on_ac; then echo "on battery power, not plugged in"; return 1; fi
    if why=$(on_hotspot); then echo "$why"; return 1; fi
    return 0
}

parse_mem() {  # sets MEM_MB from --mem-mb N; sets ARGS_SHIFT to the number of words used
    MEM_MB=0; ARGS_SHIFT=0
    case $1 in
        --mem-mb) MEM_MB=$2; ARGS_SHIFT=2 ;;
        --mem-mb=*) MEM_MB=${1#--mem-mb=}; ARGS_SHIFT=1 ;;
    esac
    case $MEM_MB in ''|*[!0-9]*) say "--mem-mb needs a whole number of MB"; exit 2 ;; esac
}

do_check() {  # prints one line; returns 0 if OK
    local why avail
    if ! why=$(conditions_ok); then
        echo "macnode: NOT OK: $why"; return 1
    fi
    avail=$(avail_mb)
    if [ $((avail - MEM_MB)) -lt "$MIN_MB" ]; then
        echo "macnode: NOT OK: available RAM ${avail} MB - job ${MEM_MB} MB < ${MIN_MB} MB"; return 1
    fi
    local level rate
    level=$(pressure_level); swap_rate >/dev/null; sleep 2; rate=$(swap_rate)
    if [ "$level" -ge 2 ] || [ "$rate" -gt "$SWAP_MAX_MB" ]; then
        echo "macnode: NOT OK: over the compute-bound profile: memory pressure level $level, swap $rate MB/s (work item 2676)"
        return 1
    fi
    echo "macnode: OK: AC power, not on the phone hotspot, available RAM ${avail} MB (job ${MEM_MB} MB), memory pressure level $level, swap $rate MB/s"
    return 0
}

JOB_PID=""
PAUSED=0

stop_job() {  # $1: reason. SIGTERM, then SIGKILL after 10 s, to the job's process group only.
    [ -n "$JOB_PID" ] || return
    say "STOPPING the job (process group $JOB_PID): $1"
    kill -TERM -- "-$JOB_PID" 2>/dev/null
    kill -CONT -- "-$JOB_PID" 2>/dev/null  # a paused job must run to handle SIGTERM
    local n=0
    while kill -0 -- "-$JOB_PID" 2>/dev/null && [ $n -lt 10 ]; do sleep 1; n=$((n + 1)); done
    if kill -0 -- "-$JOB_PID" 2>/dev/null; then
        say "the job did not stop after SIGTERM; sending SIGKILL"
        kill -KILL -- "-$JOB_PID" 2>/dev/null
    fi
}

on_signal() {
    trap - INT TERM HUP
    stop_job "macnode got a signal"
    wait "$JOB_PID" 2>/dev/null
    exit 143
}

do_run() {
    local why avail now low_since="" paused_since="" cond_since="" press="" level rate tick=0 rc
    if ! do_check >&2; then exit $EX_UNUSABLE; fi
    # Job control gives the job its own process group (pgid = its pid), so that signals go to it only.
    set -m
    "$@" &
    JOB_PID=$!
    set +m
    trap on_signal INT TERM HUP
    say "started the job (pid $JOB_PID)"
    while kill -0 "$JOB_PID" 2>/dev/null; do
        sleep 1
        tick=$((tick + 1))
        [ $((tick % INTERVAL)) -eq 0 ] || continue
        kill -0 "$JOB_PID" 2>/dev/null || break
        now=$(date +%s)
        avail=$(avail_mb)
        if why=$(conditions_ok); then why=""; fi
        level=$(pressure_level); rate=$(swap_rate)
        press=""
        if [ "$level" -ge 2 ] || [ "$rate" -gt "$SWAP_MAX_MB" ]; then
            press="over the compute-bound profile: memory pressure level $level, swap $rate MB/s (work item 2676)"
        elif [ $PAUSED -eq 1 ] && [ -z "$cond_since" ] && { [ "$level" -gt 1 ] || [ "$rate" -ge "$SWAP_RESUME_MB" ] ||
                [ $((now - paused_since)) -lt "$MIN_PAUSE" ]; }; then
            press="not calm yet: memory pressure level $level, swap $rate MB/s (resume below $SWAP_RESUME_MB MB/s, after ${MIN_PAUSE} s)"
        fi
        if [ "$avail" -lt "$MIN_MB" ]; then
            [ -n "$low_since" ] || low_since=$now
        else
            low_since=""
        fi
        if [ -n "$why" ] || [ -n "$low_since" ]; then
            [ -n "$why" ] || why="available RAM ${avail} MB < ${MIN_MB} MB"
            [ -n "$cond_since" ] || cond_since=$now
            if [ $PAUSED -eq 0 ]; then
                kill -STOP -- "-$JOB_PID" 2>/dev/null
                PAUSED=1; paused_since=$now
                say "PAUSED the job: $why"
            fi
            if [ -n "$low_since" ] && [ $((now - low_since)) -ge "$LOW_GRACE" ]; then
                stop_job "available RAM stayed below ${MIN_MB} MB for ${LOW_GRACE} s (now ${avail} MB)"; break
            fi
        elif [ -n "$press" ]; then
            cond_since=""  # a pressure pause: no COND_GRACE stop
            if [ $PAUSED -eq 0 ]; then
                kill -STOP -- "-$JOB_PID" 2>/dev/null
                PAUSED=1; paused_since=$now
                say "PAUSED the job: $press"
            fi
        elif [ $PAUSED -eq 1 ] && [ "$avail" -lt "$RESUME_MB" ]; then
            why="available RAM ${avail} MB < ${RESUME_MB} MB (resume level)"
        elif [ $PAUSED -eq 1 ]; then
            kill -CONT -- "-$JOB_PID" 2>/dev/null
            PAUSED=0; paused_since=""; cond_since=""
            say "RESUMED the job: available RAM ${avail} MB, memory pressure level $level, swap $rate MB/s"
        fi
        if [ $PAUSED -eq 1 ] && [ -n "$cond_since" ] && [ $((now - cond_since)) -ge "$COND_GRACE" ]; then
            stop_job "the job was paused for ${COND_GRACE} s ($why)"; break
        fi
    done
    wait "$JOB_PID"
    rc=$?
    trap - INT TERM HUP
    [ $rc -eq 0 ] || say "the job ended with exit code $rc"
    exit $rc
}

usage() {
    sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 2
}

cmd=$1
[ -n "$cmd" ] || usage
shift
case $cmd in
    check)
        parse_mem "$@"; shift $ARGS_SHIFT
        [ $# -eq 0 ] || usage
        do_check || exit $EX_UNUSABLE ;;
    run)
        parse_mem "$@"; shift $ARGS_SHIFT
        [ "$1" = "--" ] || usage
        shift
        [ $# -gt 0 ] || usage
        do_run "$@" ;;
    avail)  # the available RAM in MB, for scripts
        avail_mb ;;
    -h|--help|help) usage ;;
    *) usage ;;
esac
