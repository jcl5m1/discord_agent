"""heavy: run a heavy job with a memory limit, in a machine-wide slot, when the machine has room.

Every agent on the machine shares it, so jobs stop colliding:

    heavy --class video-decode --mem 8G -- ffmpeg -i in.insv ...
    heavy --class ml-cpu --mem 6G --cpus 4 -- python person_masks.py detect /data
    heavy --class colab --gpu L4 [--colab-in PATH]... [--colab-out DIR] -- python train.py ...
    heavy --class hdd-io --disk hdd [--io-mb 30] -- rsync -a /mnt/hdd12t/x/ ~/y/
    heavy --class io --mem 1G -- rsync -a ~/big/ ~/copy/      (one big copy at a time, disk nvme by default)
    heavy status
    heavy stop <job>... | --class C | --all-nonprod  [--why TEXT] [--dry-run]
    heavy colab-login        (the user's one-time Colab sign-in on this machine)

- Stop (#1071): to free the machine (e.g. for a demo), `heavy stop` stops jobs by unit, pid or name, every job of a
  class, or every job that is not prod. It stops only the job's own scope heavy-<class>-<pid>, the containers labelled
  with it, or (a job that waits) its heavy process: never a parent unit, never the harness (discord-agent*.service).
  Prod jobs and holds are stopped only when named. Not paused: a stopped GPU job frees its GPU memory. It prints how
  to rerun each job (heavy records the command and folder), logs to data/heavy/stops.jsonl, and heavy status lists
  the stops of the last 24 h. The stopped job's heavy logs "stopped" and exits with the job's code.
- Colab (#1573): --class colab runs the job on a Google Colab runtime paid with the user's compute units, not on this
  machine: GPU policy (T4/L4; A100/H100/G4 only with --colab-allow-big and HEAVY_COLAB_BIG_OK=1), a daily CU budget
  (HEAVY_COLAB_DAILY_CU), upload, log, download and an always-stopped runtime. See harness/heavy_colab.py.
- Slots: each class has HEAVY_SLOTS slots on the machine (default video-decode=1, gpu=1, ml-cpu=2, android-emulator=1,
  colab=1, io=1, hdd-io=1, default=3). A job waits for a free slot of its class and says who holds them.
- Big copies (#2661): class io (one slot, default disk nvme) for big copies and moves on the NVMe disk; class hdd-io
  (one slot, default disk hdd) for the HDD. So big copies run one at a time, with the disk IO budget below.
- Disk IO budget (work item 2535, harness/heavy_io.py; its docstring has the design): a job with --disk nvme|hdd (or
  a class with a default disk, HEAVY_DISK_CLASSES "hdd-io=hdd,video-decode=nvme,io=nvme") waits until its share (--io-mb,
  else HEAVY_DISK_JOB_MB "nvme=100,hdd=30" MB/s) fits in the disk's budget (HEAVY_DISK_BUDGET "nvme=200,hdd=60") next
  to the shares of the running disk jobs, and while the disk is busy (IO pressure, busy %). While it runs, heavy
  measures its IO rate; over its allowance on a busy disk, its scope is frozen (cgroup.freeze) for part of each
  second. Containers: `docker run $HEAVY_DOCKER_IO --memory 1g --memory-swap 1g` (--device-read-bps/
  --device-write-bps of the share; --memory-swap equal to --memory: no swap, #2661). While a job of a higher priority
  waits for the disk of a running --prio low job, the low job yields: its share goes down to HEAVY_DISK_YIELD_MB (5;
  0: off), and it runs in turns with pauses of at most 5 min (work item 2996). After 5 min of running, a job counts
  with its measured use x 1.5 (HEAVY_DISK_COUNT measured; declared: off); a start on room freed this way needs a calm
  disk, one start per 5 min (work item 3007).
- Pressure profile (work item 2676, harness/heavy_gov.py; its docstring has the design; thresholds in
  harness/pressure.py): HEAVY_PROFILE=compute-bound (default) keeps the node compute-bound. While memory pressure or
  swap is over the profile, no non-prod job starts and the running non-prod jobs pause one at a time, lowest rank
  first (each job's heavy process freezes its own scope and pauses its labelled containers). While only a disk is
  over, this applies only to the jobs that use that disk in a measured real share (#2724, harness/heavy_use.py). A
  pause for IO that does not help ends after 2 min, and each pause after 15 min. Log: data/heavy/governor.jsonl.
- Health gate: a job waits while system health (memory) is warn or critical, or the disk is full
  (data/health.json, data/disk.json). --force skips the gate, not the slot.
- Room next to holds: a hold is a slot taken by a program that is not a heavy job (its name starts with
  "hold:", e.g. the map updater's "hold: big reconstruction 6d515cee (15252 images, up to 21 GiB)").
  A hold can declare its peak ("up to N GiB" in the name, or "peak_gib" in its slot info). A big job
  (--mem >= 4G, no --mem limit, or class android-emulator) starts only if
  --mem + sum(declared peak - used now) of the active holds <= MemAvailable - margin.
  "Used now" is the memory.current of the hold's "cgroup" (slot info), else 0: the whole peak is kept free.
  A hold with "big" in its name and no declared peak stops all big jobs. Small jobs are not checked.
- Pass and block lists of a hold (placeframe #1119, demo mode): a hold started with --pass-kinds K1,K2 and/or
  --pass-prio P lets a job of such a kind (--kind, or HEAVY_KIND) or priority start as if the hold were not there.
  --block-prio P1,P2: a job of such a priority waits while the hold is on, also a small job (unless it passes).
  Example (ops/demo_mode.py): heavy --class demo-hold --mem 64M --force --pass-kinds phone,demo --block-prio low
  --name "hold: big demo mode (#1119)" -- sleep infinity
  The margin is HEAVY_MEM_MARGIN_GIB (default 2). Running jobs are never stopped by this rule; --force does
  not skip it (as with the slot). heavy status and the waiting job say why it waits.
- Room next to running big jobs: the sum also keeps (--mem - used now) of each running heavy job with
  --mem >= 4G free ("used now": memory.current of its scope + its labelled containers; never below 0).
  A running job with no limit keeps 0 (unknown) but the waiting reason lists it.
- Reserve (HEAVY_RESERVE, default "ingest=6"): memory kept for one class that holds cannot take. A big job of a
  reserved class whose --mem, plus the --mem of the running jobs of its class, fits in the reserve does not count
  the holds' kept room; it still needs --mem + what running big jobs may still take <= MemAvailable - margin. The
  owner of a hold keeps its build's cap below the machine's RAM less the reserve (placeframe #728: the ingest part of
  an upload, the frames of a recording, runs while a big reconstruction holds the machine).
- Limits: the job runs in its own systemd scope (systemd-run --user --scope) with MemoryMax (--mem),
  MemorySwapMax (--swap; default HEAVY_SWAP, else 0: no swap, #2672; it was 1G) and, with --cpus, CPUQuota. Over the limit, the kernel stops the job, not the
  machine. The scope is named heavy-<class>-<pid>; HEAVY_UNIT holds the name.
- User bus (#2341): heavy sets XDG_RUNTIME_DIR=/run/user/<uid> and DBUS_SESSION_BUS_ADDRESS=unix:path=
  $XDG_RUNTIME_DIR/bus if they are unset, so a cron caller needs no env lines. Values that are set stay.
- CPU next to a big build (#2189): while a hold whose reason has HEAVY_BUILD_CPU_MATCH ("big reconstruction") is
  active, the scopes of all running non-prod jobs share HEAVY_BUILD_CPU_CORES cores (default 8; 0: off): each job
  sets CPUQuota = cores / n on its own scope in its poll loop, and its --cpus limit (or none) again after the hold.
- Exit code: the job's own exit code. A job ended by a signal (the kernel's OOM kill at MemoryMax: SIGKILL) gives
  128 + the signal number, as a shell does (137 for SIGKILL, 143 for SIGTERM; #1879: it was 256 - N, e.g. 247).
  systemd-run gets --expand-environment=no (systemd >= 254): a $ in the job's arguments stays as it is.
- Stops with its caller: if heavy is stopped (Ctrl-C, SIGTERM, a timeout) it stops the whole scope and
  the Docker containers labelled heavy.unit=$HEAVY_UNIT (start them with `--label heavy.unit=$HEAVY_UNIT`
  and a `--memory` limit: containers run outside the scope). If heavy itself is killed hard, the next
  heavy run or the uptime monitor's sweep stops what it left.
- Slow stop (#1889): when `systemctl --user stop <unit>.scope` takes over STOP_TIMEOUT_S (60 s; disk stalls, a slow
  vLLM EngineCore), heavy sends SIGKILL to the scope (`systemctl --user kill --signal=SIGKILL`) and waits up to
  KILL_WAIT_S (60 s) until it is inactive. A yield then goes on as usual (back-off, rerun). If the scope (or the job's
  process) still does not stop, heavy does not run the job again: it prints an error and exits with STUCK_RC (71).
- Log: one line per job in data/heavy/jobs.jsonl: who, class, command, wait and wall time, exit
  code, and the scope's totals: peak_mib (memory.peak, incl. the file cache the job caused),
  anon_peak_mib (the job's own memory, the max of the samples), CPU seconds, MiB read and written.
  Sampled every second for the first 10 s, then every POLL seconds; a job under 1 s has no totals. Labelled containers run outside the scope:
  their cgroup totals are the ctr_* keys (summed over the job's containers). "inputs" lists the job's
  input files (--input PATH, repeatable, and the command's arguments that are existing files) with
  size, mtime and id = sha1(size + first MiB)[:16], so the same input processed twice is visible;
  a directory gives its file count and bytes (first 10000 files).
- Gradle: a gradle/gradlew command gets --no-daemon and -Pkotlin.compiler.execution.strategy=in-process,
  so the build and the Kotlin compiler run in the scope (an already running Gradle or Kotlin daemon would
  do the work outside the limit and stay after the job). An explicit choice in the command or the
  environment is kept. See gradle_cmd().

- RAM rule (HEAVY_RAM_MAX_FRACTION, placeframe #786/#485): when set (a number, or "<toml>:<key>" of a central
  config), a big job starts when --mem + max(machine RAM used now, --mem of running big jobs + declared peaks of
  holds) <= fraction x MemTotal; this replaces the margin rule above (holds without a declared peak still block).
  While the RAM rule is on, a big job also waits while the machine pages: swap in + out >= HEAVY_SWAP_MBS_MAX
  (default 32 MB/s; 0: off; placeframe #807). MemAvailable does not count what the services keep in swap.
  #1975: paging does not stop a job when MemAvailable - --mem >= HEAVY_SWAP_HEADROOM_GIB (default 8; 0: off), or
  when it has waited HEAVY_SWAP_WAIT_MAX_S (default 1800; 0: off) since paging first stopped it. Swap-in of old
  pages and reclaim for high-order allocations page with much free RAM; that must not keep the GPU idle.
- Wait poll (placeframe #2488): a waiting job checks every POLL (5) s in its first 2 min, then every 15 s; a prod
  job always every 5 s. A released slot touches data/heavy/wake/<class>: the waiters of that class check at once.
  A "<toml>:<key>" setting parses the toml file once while its mtime and size stay; waiters share one GPU
  utilization sample (data/heavy/cache/gpu_util.json, at most 4 s old). 12-28: waiters used 18447 s CPU a day.
- Priority (--prio, or HEAVY_PRIO; placeframe #786): prod > normal (default) > low. A job does not start while a
  job of a higher priority waits for the same class. First source (HEAVY_FIRST=1; placeframe work item 2515, user
  12-29: phone uploads first): within one priority, a job without the mark does not start while a job with the mark
  waits for the same class. The mark stops no running job. Yield: a running job that is not prod is stopped when a prod
  job has waited HEAVY_YIELD_S (default 60; 0: never) for a slot of its class (only the newest non-prod job of the
  class yields); it waits again (max_wait again) and then runs its command again from the start (the log line has
  "yielded": n). A signal while it waits again stops heavy, as usual. A build hold that waits for its gpu slots
  (placeframe reconstruct_ram.HeavyHold) writes a prod wait file too.
- One rank scale (placeframe work item 2523): every rule that compares priorities (slot order, yield, GPU memory
  preemption, compute yield) uses heavy.rank / heavy.outranks: phone prod (prod + HEAVY_FIRST) > other prod =
  containers = build holds > normal > low. Test runs (#2527) use --prio low in their own class.
- Yield back-off (#1842, placeframe #1835: a low GPU job yielded 3 times in 8 min; each rerun 2 s later reloaded
  8.3 GiB from the HDD). After yield K the job waits min(HEAVY_YIELD_BACKOFF_S x 2^(K-1), HEAVY_YIELD_BACKOFF_MAX_S)
  before it waits for a slot again (default 60 s, doubling, up to 900 s; 0: off). A run of HEAVY_YIELD_RESET_S
  (default 1800) or more before a yield starts the count again at 1. Then a job of a GPU class reruns only when its GPU
  memory (--gpu-mem + margin + kept for production builds) fits for HEAVY_YIELD_STEADY_S (default 60; 0: off) without
  a break. The job's output and heavy status say "back-off: waits N s after yield K"; the log line has
  "waits" {"backoff": s}.
- Short GPU lane (class gpu-short, placeframe #1035): its own slot (1 unless HEAVY_SLOTS names it) for GPU jobs of
  minutes (person masks), so they do not wait hours behind the long jobs and build holds of class gpu. The GPU memory
  rules below apply to it as to gpu; build holds do not take its slot.
- GPU memory (classes gpu and gpu-short): a job starts only if the GPU has --gpu-mem (GiB, default HEAVY_GPU_MEM_GIB 4.5) plus
  HEAVY_GPU_MARGIN_GIB (default 1) free now (nvidia-smi). So the gpu class can have more than 1 slot on a big card.
- GPU memory for production builds (placeframe #897): HEAVY_GPU_BUILD_RESERVE_GIB (a number, or "<toml>:<key>"; default
  0: off) is GPU memory kept for the production builds at all times, also when no build runs (a build can start at
  any moment and does not wait for heavy). A hold in a GPU stage (it holds or waits for gpu slots) can declare more
  ("gpu_gib" in its slot info). The builds' processes are those of the containers in HEAVY_GPU_PROD_CONTAINERS (comma
  list of names) and of the holds' "cgroup"; what they use now is subtracted: kept = max(0, need - used now).
  A gpu job that is not prod starts only if --gpu-mem + margin + kept is free. A running gpu job that is not prod
  yields when the free GPU memory is below what is kept (plus the need of prod gpu jobs that waited HEAVY_YIELD_S for
  GPU memory): the job with the lowest priority, newest first, that uses GPU memory now, is stopped and runs again from
  the start when there is room (as a yield for a slot; the log line has "yielded"). Not paused: a paused (SIGSTOP)
  CUDA process keeps its GPU memory. So a low job must be safe to run again from the start (research and test jobs).
  heavy status lists the GPU memory of every process (heavy jobs, containers, others).
  #2357: the reserve is measured: min(HEAVY_GPU_BUILD_RESERVE_GIB, max(HEAVY_GPU_BUILD_RESERVE_FLOOR_GIB (1),
  the builds' peak GPU use over HEAVY_GPU_BUILD_RESERVE_WINDOW_H (12 h) + HEAVY_GPU_BUILD_RESERVE_MARGIN_GIB (0.5))).
  heavy-gpu-check.timer and the GPU monitor record the builds' use per hour (data/heavy/gpu/build_use.json). With a
  history shorter than the window or with gaps, the configured value stays (12-27: 4.5 GiB kept for builds at 0.5).
- Placeframe #1181 (on from the Unix time HEAVY_ADMISSION_1181_FROM, a number or "<toml>:<key>": central config
  home.heavy_admission_1181_from; unset: off). On 12-08 gpu jobs waited 23,824 s with the GPU idle.
  * Holds of one container count once: two build holds with the same "cgroup" (one reconstructor container builds one
    build at a time) keep the larger declared peak, not the sum, in the RAM and margin rules.
  * Idle-GPU slots: a job of a GPU class that waits only for a slot (the GPU memory fits) takes one of
    HEAVY_GPU_IDLE_SLOTS extra slots (<class>.<n>.lock after the normal ones) when the GPU was idle (utilization
    <= HEAVY_GPU_IDLE_PCT %) for HEAVY_GPU_IDLE_S. Build holds never take these slots, and a job in one does not
    yield its slot to a prod waiter (that would not free a normal slot).
    #1872: with HEAVY_GPU_IDLE_MEAN_PCT set (a number or "<toml>:<key>"), the GPU is idle when its mean utilization
    over HEAVY_GPU_IDLE_S (the job's own polls) is at or below that %: bursty GPU jobs leave the GPU idle in gaps of
    seconds, never 60 s without a break. Then an idle-GPU slot also keeps free the GPU memory that the running
    GPU-class jobs declared (--gpu-mem, else HEAVY_GPU_MEM_GIB) and do not use yet. Unset: as before.
  * Wait reasons: the job log line has "waits" {reason: s} (health, hold, ram, paging, prio, gpu-mem, slot) and, for
    GPU classes, "waits_gpu_idle" {reason: s with the GPU idle}; ops/job_report.py sums them.

- GPU scheduler (#1906, harness/heavy_gpu.py; HEAVY_GPU_SCHED = off (default) | shadow | on). User design 12-20:
  admit a GPU job when the MEASURED free GPU memory is enough; pause a job that grows when memory runs low; at most
  one paused job. on: a job of a GPU class starts when max(--gpu-mem, learned peak) + HEAVY_GPU_SCHED_MARGIN_GIB fits
  in free GPU memory - production reserve - the ramp of new jobs (need until HEAVY_GPU_RAMP_S) - low water - the
  head-of-queue reservation, up to HEAVY_GPU_MAX_JOBS jobs per class (extra slots; #2140: no extra slot for a
  non-prod job while a build hold is in a GPU stage, as the GPU time is shared); one admission at a time.
  A 1 Hz monitor (in a heavy process) pauses a --pausable grower (cuda-checkpoint + SIGSTOP) or requeues the youngest
  job (stop, rerun later) below HEAVY_GPU_LOW_WATER_GIB; heavy-gpu-check.timer (`heavy gpu-check`) writes the health
  state each minute. Holds: --until (end), --block-classes (scope). shadow: logs what it would do, no change.
  `heavy gpu-report [hours]`: the numbers of a period. Flags: --pausable, --preempt requeue|never, --resumable.
- Prod preemption (#2357, scenario 17; HEAVY_GPU_SCHED=on): when a prod GPU job has waited HEAVY_GPU_PROD_PREEMPT_MIN
  (10; 0: off) for GPU memory, the monitor stops the lowest-priority running --resumable job (not prod, not --preempt
  never) whose GPU use frees enough (of those, the smallest). Its heavy process puts it back into the queue at once
  (no back-off; "preempts" in the job log). A job without --resumable is never stopped for this. Each preemption goes
  to data/heavy/stops.jsonl and heavy status. 12-27: a prod person-mask job waited 32 min behind a low signage VLM job.
- Paused job gives its GPU memory back (#2757, scenario 18; HEAVY_GPU_SCHED=on): a job that the pressure governor paused
  keeps its GPU memory at 0 % GPU use. When another GPU job has waited HEAVY_GPU_PAUSED_PREEMPT_MIN (3; 0: off) in total
  for GPU memory (not for RAM, the governor or a priority), and the job is paused at least that long, the monitor stops
  the paused job in the same way (thaw, SIGTERM, requeue with no back-off, "preempts"; "preempt_why" gives the reason).
  The paused job must be --resumable, not prod, not --preempt never, and must not outrank the waiter. It is stopped only
  if the waiter then starts: its place in the queue, the memory and a slot are checked. No turns between equal jobs: the
  stopped job waits again behind the waiter, and it can later stop only jobs of a lower rank by this rule. It does not
  start while the node is over its pressure profile, also for a disk that it does not declare and with no time limit.
  12-30: a low signage VLM job, paused for IO, held 11.2 GiB while a gpu-short job waited.
- RAM preemption (#2784, scenario 19, harness/heavy_ram.py; all classes): when MemAvailable stays below
  HEAVY_RAM_PREEMPT_PCT % (default HEALTH_WARN_PCT, 10) of the RAM for HEAVY_RAM_PREEMPT_MIN minutes (0.5; 0: off),
  one running job stops and goes back into the queue with no back-off ("preempts", "preempt_why"). The job must be
  --resumable, not prod, not --preempt never, run for at least 5 min and use at least HEAVY_RAM_PREEMPT_GIB (1) GiB of
  RAM. The lowest rank goes first, then the job that uses the most. The next stop comes 2 min later at the earliest. A job is
  stopped at most 2 times per hour. It starts again when the health gate and the RAM rule allow it and MemAvailable
  covers its RAM, the low level and 1 GiB for 5 min; this last condition ends 30 min after the stop.
- Measured RAM admission (#2102, user 12-24; HEAVY_RAM_ADMIT = off | shadow (default: log only) | on, read at each
  check from data/heavy/overrides.json, the environment, then harness/config.py). on: a big job starts when its expected
  peak (learned RAM peak x HEAVY_RAM_PEAK_FACTOR 1.2, at most --mem; no history: --mem, capped by
  HEAVY_RAM_NOHIST_CAP_GIB if set) <= MemAvailable - HEAVY_RAM_FLOOR_GIB (4) - what running heavy jobs still need to
  reach their expected peaks (expected peak - anon used now) - the declared peaks of holds (less their use). It waits
  while memory PSI full avg10 >= HEAVY_RAM_PSI_FULL_MAX (10 %) or swap >= HEAVY_RAM_SWAP_MAX_PCT (80 %) used; paging
  (HEAVY_SWAP_MBS_MAX, #1975) still applies. This replaces the RAM rule and the margin rule; holds without a declared
  peak, --block-prio, the class reserve and --mem as MemoryMax stay. The check and the slot take run under one lock
  (data/heavy/ram/admit.lock), so two waiters do not both take the same room. Learned peaks: data/heavy/gpu/peaks.json
  "ram_all" (anon peak of the scope + its labelled containers; written from this change on). Each change of a waiter's verdicts (old rule, measured
  rule) is a line in data/heavy/ram/decisions-DAY.jsonl. #2141: in mode on the measured rule checks every job (not only
  big ones; an expected peak below HEAVY_RAM_MIN_GIB 0.5 always starts). A running job with no history (of its
  signature, or of its script without arguments: "class:~script") keeps min(--mem, max(anon now +
  HEAVY_RAM_NOHIST_MARGIN_GIB 1, HEAVY_RAM_NOHIST_FALLBACK_GIB 2)). After HEAVY_RAM_WAIT_MAX_MIN (30) of a measured RAM
  wait, a job starts if MemAvailable - floor - what running jobs still need - at most HEAVY_RAM_HOLD_WAIT_GIB (2) of
  the holds' growth covers its peak (#2221). A job that ends before its first usage sample (< 1 s) learns a 1 MiB
  peak, so it is below HEAVY_RAM_MIN_GIB next time (#2221). HEAVY_RAM_URGENT_PRIOS (prod) jobs need only
  MemAvailable - floor. The log has "branch" (small, psi, swap, urgent, room, wait-limit).
- RAM fit (#2672, user 12-30: "queue jobs that don't fit in physical RAM, reduce swap"; HEAVY_RAM_ADMIT=fit, the
  default; off | shadow | on keep the rules above). A job starts only if its expected peak (as above: learned peak x
  HEAVY_RAM_PEAK_FACTOR, at most --mem; no history: --mem) <= MemTotal - HEAVY_RAM_RESERVE_GIB (4: the OS and a floor
  of page cache) - resident memory now (MemTotal - MemFree - file cache - KReclaimable - SwapCached: anon, shmem,
  unreclaimable kernel and driver memory of every process, heavy or not) - what running heavy jobs may still take to
  reach their expected peaks (a running job with no history keeps its full --mem; HEAVY_RAM_FIT_NOHIST=used: the
  #2141 estimate) - what holds with a declared peak may still take (peak - the anon of their cgroup). Swap is never
  room. Every job of HEAVY_RAM_MIN_GIB or more is checked. No time limit: a job that does not fit waits (until
  --max-wait), and heavy status says what it waits for and the room now. HEAVY_RAM_URGENT_PRIOS (prod) jobs skip the
  room of running jobs and holds, not the physical RAM. A job whose expected peak is above MemTotal - reserve can
  never fit: heavy exits 76 at once and says to use Colab, Vast.ai or a smaller batch (not holds). PSI, the swap %,
  paging, holds without a declared peak, --block-prio and the class reserve stay. The check and the slot take run
  under the admission lock. Why the old rules let the machine overcommit: the margin rule checked only big jobs
  (--mem >= 4G) and counted a running job with no limit as 0; the measured rule was in shadow mode and gave up after
  HEAVY_RAM_WAIT_MAX_MIN. Most of the RAM users (MinIO, Gradle daemons, containers, services) are not heavy jobs.
- Unified memory (#2736; gx10, NVIDIA GB10): the GPU uses the system RAM, but the driver does not charge GPU memory to
  the job's cgroup. heavy then adds the GPU memory of the job's processes (scope and labelled containers) to the RAM
  that the job uses now, and to its learned peak. A machine has unified memory when nvidia-smi works and gives "[N/A]"
  as memory.total. The learned peaks there have their own key "ram_uma" in peaks.json: the older "ram_all" values
  have no GPU memory, so they do not count, and a job keeps its full --mem until its next run ends. --mem does not
  limit GPU memory, so the expected peak can be above --mem there, up to the measured peak.

Exit code: the job's; 75 if it waited longer than --max-wait; 71 if its scope did not stop (#1889); 76 if the job
can never fit on the GPU (#1906, HEAVY_GPU_SCHED=on) or in RAM (#2672); 2 for a usage error.
Give-up file (placeframe #2455): when HEAVY_GIVEUP_FILE is set, exit 75 first writes a JSON file at that path
(rc, why: the last "heavy: waiting:" text, reason, class, name, cmd, max_wait_s, waited_s, pid, at). The caller reads
it instead of searching the log. Without the variable heavy writes nothing (as before).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import signal
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import config

DIR: Path = config.DATA_DIR / "heavy"
LOG: Path = DIR / "jobs.jsonl"
# placeframe #1035: a lane for short GPU jobs (person masks: run p50 21 s, p95 202 s) next to the long ones of the gpu
# class (builds, floor plan, research: 20 to 80 min). Its own slots (1 by default), the same GPU memory rules as gpu.
SHORT_GPU_CLASS = "gpu-short"
IO_CLASS = "io"  # #2661: big copies and moves (cp, rsync, tar, docker cp): one at a time, disk nvme by default
POLL = 5.0
GATE_FRESH = 300  # health/disk state older than this is ignored (the monitor isn't running)


def slots() -> dict[str, int]:
    # these have their slots unless HEAVY_SLOTS names them. #2661: io and hdd-io (big copies and moves) have 1 slot
    out = {"default": 3, SHORT_GPU_CLASS: 1, "colab": 1, IO_CLASS: 1, "hdd-io": 1}
    for pair in config.HEAVY_SLOTS.split(","):
        name, _, n = pair.partition("=")
        if name.strip() and n.strip().isdigit():
            out[name.strip()] = int(n)
    return out


def _cls(name: str) -> str:
    return re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-") or "default"


# ------------------------------------------------------------- slots
class Slot:
    """A machine-wide slot: an flock on data/heavy/<class>.<n>.lock, held while the job runs."""

    def __init__(self, cls: str, n: int):
        self.path = DIR / f"{cls}.{n}.lock"
        self.cls = cls
        self.fd: int | None = None

    def try_take(self, info: dict) -> bool:
        DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps(info).encode())
        self.fd = fd
        return True

    def update(self, extra: dict) -> None:
        """Add fields to the info in the slot file (work item 2535: the measured IO rate of a disk job)."""
        if self.fd is None:
            return
        try:
            info = json.loads(self.path.read_text() or "{}")
            data = json.dumps({**info, **extra}).encode()
            os.pwrite(self.fd, data, 0)  # write, then cut: a reader never sees an empty file
            os.ftruncate(self.fd, len(data))
        except (OSError, ValueError):
            pass

    def release(self) -> None:
        if self.fd is not None:
            os.ftruncate(self.fd, 0)
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None
            wake_waiters(self.cls)  # #2488: a waiter of this class checks again now, not at its next poll


def holders(cls: str | None = None) -> list[dict]:
    """Who holds slots now (the info each running job wrote into its slot file)."""
    out = []
    for p in sorted(DIR.glob("*.lock")) if DIR.exists() else []:
        if cls and not p.name.startswith(cls + "."):
            continue
        try:
            fd = os.open(p, os.O_RDONLY)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)  # nobody holds it
        except OSError:
            try:
                out.append({"slot": p.stem, **json.loads(p.read_text() or "{}")})
            except ValueError:
                out.append({"slot": p.stem})
        finally:
            os.close(fd)
    return out


def take_slot(cls: str, info: dict) -> Slot | None:
    for n in range(slots().get(cls, slots()["default"])):
        s = Slot(cls, n)
        if s.try_take(info):
            return s
    return None


class Lease:
    """Public in-process slot API (#2359): take one slot of a class in this process, with a priority and a wait limit,
    and give it back. For work that runs inside a Python process, not as a bin/heavy job:

        with heavy.Lease("hdd-io", "copy x", prio="prod", max_wait_s=600) as lease:
            if lease.got: ...           # held; lease.release() gives it back early

    Rules (as a bin/heavy job): it does not take the slot while a job of a higher priority waits for the class
    (ahead()); while it waits, its wait file says so, so jobs of a lower priority wait behind it (prio prod first).
    No running job is stopped for it. After max_wait_s it gives up: got stays False (0: one try). The slot file holds
    the info (heavy status lists it) with unit "" (heavy stop and the GPU monitor act only on heavy-* scopes).
    Attributes after take(): got, waited (s), why (the last wait reason), said (it waited and called on_wait);
    held_s after release(). on_wait(why) is called once, at the first wait. One wait file per process: one Lease
    waits at a time in a process. The wait file is removed when take() returns or raises.
    disk, io_mb (work item 2535): with a disk ("nvme", "hdd"), take() also waits for the share io_mb (MB/s; default
    HEAVY_DISK_JOB_MB) in the disk budget (heavy_io.room). Without it, a holder of a class with a default disk
    (HEAVY_DISK_CLASSES: hdd-io) still counts in the budget with the default share. heavy can not slow an in-process
    holder."""

    def __init__(self, cls: str, name: str, prio: str = "normal", max_wait_s: float = 0.0, kind: str | None = None,
                 blocked: str = "slot", poll_s: float = 5.0, on_wait=None, clock=time.monotonic, sleep=time.sleep,
                 disk: str | None = None, io_mb: float | None = None):
        if prio not in PRIOS:
            raise ValueError(f"prio {prio!r}: one of {', '.join(PRIOS)}")
        self.cls, self.name, self.prio, self.max_wait_s = _cls(cls), name, prio, float(max_wait_s)
        self.kind, self.blocked, self.poll_s, self.on_wait = kind, blocked, float(poll_s), on_wait
        self.clock, self.sleep = clock, sleep
        self.disk, self.io_mb = disk, io_mb  # work item 2535: with disk, the take also waits for the disk budget
        self.slot: Slot | None = None
        self.got, self.said, self.waited, self.held_s, self.why = False, False, 0.0, 0.0, ""
        self._t_got = 0.0

    def __enter__(self) -> "Lease":
        self.take()
        return self

    def __exit__(self, *exc) -> None:
        self.release()

    def info(self) -> dict:
        return {"pid": os.getpid(), "unit": "", "who": os.environ.get("WORKLOG_WORKER") or os.environ.get("USER", "?"),
                "name": self.name, "cmd": " ".join(sys.argv)[:300], "prio": self.prio,
                **({"kind": self.kind} if self.kind else {}), **({"first": True} if first_env() else {}),
                **({"disk": self.disk, "io_mb": self.io_mb} if self.disk else {}), "since": time.time()}

    def take(self) -> bool:
        """Wait for the slot (at most max_wait_s); True when held. A second take() while held returns True."""
        if self.slot is not None:
            return True
        info = self.info()
        t0 = self.clock()
        disk_busy, blocked = None, self.blocked
        if self.disk:
            from . import heavy_io
            disk_busy = heavy_io.Busy()
            info["io_mb"] = heavy_io.share(self.disk, self.io_mb)
        try:
            while True:
                why, slot, blocked = ahead(self.cls, self.prio, info["pid"]), None, self.blocked
                if why is None and self.disk:  # work item 2535: the budget check and the take under the disk lock
                    with heavy_io.lock(self.disk):
                        why, _kind = heavy_io.room(self.disk, info["io_mb"], info, disk_busy,
                                                   pressure_ok=self.clock() - t0 >= heavy_io.pressure_wait_max_s())
                        if why is None:
                            slot = take_slot(self.cls, {**info, "run_since": time.time()})
                        else:
                            blocked = "disk"
                elif why is None:
                    slot = take_slot(self.cls, {**info, "run_since": time.time()})
                if why is None:
                    if slot is not None:
                        self.slot, self.got, self._t_got = slot, True, self.clock()
                        self.waited = self._t_got - t0
                        return True
                    busy = ", ".join(str(x.get("name") or x.get("cmd", ""))[:60] for x in holders(self.cls)) or "?"
                    why = f"the {self.cls} slot is in use: {busy}"
                self.why = why
                waited = self.clock() - t0
                if waited >= self.max_wait_s:
                    self.waited = waited
                    return False
                if not self.said:
                    self.said = True
                    if self.on_wait:
                        self.on_wait(why)
                _say_wait({**info, "blocked": blocked, "reason": "disk" if blocked == "disk" else "slot"}, self.cls, why)
                self.sleep(max(0.0, min(self.poll_s, self.max_wait_s - waited)))
        finally:
            if self.said:
                _say_wait(info, self.cls, None)

    def release(self) -> None:
        """Give the slot back (no-op when not held)."""
        if self.slot is not None:
            try:
                self.slot.release()
            finally:
                self.slot = None
                self.held_s += self.clock() - self._t_got


# ------------------------------------------------------------- the gate
def gate() -> str | None:
    """Why a job must wait now (None: it may start)."""
    now = time.time()
    for path, key, bad in ((config.DATA_DIR / "health.json", "level", ("warn", "critical")),
                           (config.DATA_DIR / "disk.json", "level", ("full", "critical"))):
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if now - state.get("ts", 0) < GATE_FRESH and state.get(key) in bad:
            what = "memory" if path.name == "health.json" else "disk"
            reasons = "; ".join(state.get("reasons", [])) or f"{state.get('pct', '?')}% used"
            return f"system health: {what} {state[key]} ({reasons})"
    return None


# ------------------------------------------------------------- room next to holds
GIB = 1024 ** 3
BIG_MEM = 4 * GIB  # a job with --mem at or above this is "big" for holds that declare no peak
CGROUP_ROOT = Path("/sys/fs/cgroup")
BIG_CLASSES = ("android-emulator",)  # always big: an emulator takes several GiB, whatever --mem says


def hold_small_min() -> int:
    """HEAVY_HOLD_SMALL_MIN_GIB (placeframe #2140, default 2): a non-prod job below BIG_MEM with at least this --mem
    also waits for the RAM that holds declared (smaller jobs: the health gate only)."""
    try:
        return int(float(os.environ.get("HEAVY_HOLD_SMALL_MIN_GIB", "2")) * GIB)
    except ValueError:
        return 2 * GIB


def margin_gib() -> float:
    try:
        return float(os.environ.get("HEAVY_MEM_MARGIN_GIB", "2"))
    except ValueError:
        return 2.0


def parse_mem(mem: str) -> int | None:
    """Bytes of a systemd memory size ("5G", "512M", "1.5G", "2048"); None for "infinity" or nonsense."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*", str(mem), re.I)
    if not m:
        return None
    return int(float(m.group(1)) * 1024 ** "_KMGT".index(m.group(2).upper() or "_"))


def mem_total() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def ram_max_fraction() -> float | None:
    """The part of the RAM that all work may use together (placeframe #786/#485: 0.90), or None (the margin rule).
    HEAVY_RAM_MAX_FRACTION: a number, or "<toml file>:<dotted key>" read from a central config (e.g. placeframe's
    config/placeframe.toml:home.ram_max_fraction), read at each check, so a change there applies at once."""
    f = setting("HEAVY_RAM_MAX_FRACTION")
    return f if f is not None and 0 < f <= 1 else None


_toml_cache: dict = {}  # path -> ((mtime_ns, size), parsed toml) (#2488)


def _toml(path: Path) -> dict:
    """The parsed toml file, cached while its mtime and size stay the same (#2488). A waiting heavy process read
    settings at each poll; each read parsed the 200 KB placeframe.toml again: about 85 % of a waiter's CPU (12-28:
    18447 s CPU of heavy processes in a day). A change of the file still applies at the next read."""
    st = path.stat()
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _toml_cache.get(path)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    import tomllib
    data = tomllib.loads(path.read_text())
    _toml_cache[path] = (stamp, data)
    return data


def setting(name: str) -> float | None:
    """A number setting of the environment: a number, or "<toml file>:<dotted key>" read from a central config (read at
    each call, so a change there applies at once). None: not set or broken."""
    v = override(name)
    if v is None:
        v = os.environ.get(name, "").strip()
    if not v or v == "off":
        return None
    try:
        if ":" not in v:
            return float(v)
        path, _, key = v.rpartition(":")
        node = _toml(Path(path).expanduser())
        for k in key.split("."):
            node = node[k]
        return float(node)
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        return None


# placeframe #1872: data/heavy/overrides.json (untracked) overrides HEAVY_* number settings at once, also for agents that
# inherited the harness's .env at its start (a .env edit reaches them only after a harness restart). It is read at each
# setting() call and wins over the environment, which wins over the toml it points to. Format:
#   {"settings": {"HEAVY_GPU_IDLE_MEAN_PCT": "off"}, "reason": "...", "at": "2026-12-21T10:00:00Z"}
# A value is "off" or null (the setting is unset), a number, or "<toml file>:<dotted key>". A key that is missing, a
# missing file or bad JSON: no override (bad JSON logs one warning per process).
_override_warned = False


def override_file() -> Path:
    return DIR / "overrides.json"


def override(name: str) -> str | None:
    global _override_warned
    path = override_file()
    try:
        text = path.read_text()
    except OSError:
        return None
    try:
        values = json.loads(text).get("settings", {})
        if not isinstance(values, dict):
            raise ValueError("settings is not an object")
    except (ValueError, AttributeError) as e:
        if not _override_warned:
            _override_warned = True
            print(f"heavy: {path}: bad override file, ignored ({e})", file=sys.stderr, flush=True)
        return None
    if name not in values:
        return None
    v = "off" if values[name] is None else str(values[name]).strip()
    return "off" if v.lower() == "off" else v


def fix_1181(now: float | None = None) -> bool:
    """placeframe #1181: the admission changes are on from the Unix time HEAVY_ADMISSION_1181_FROM (0: always)."""
    t = setting("HEAVY_ADMISSION_1181_FROM")
    return t is not None and (time.time() if now is None else now) >= t


def _gpu_mode() -> str:
    """HEAVY_GPU_SCHED (#1906): off (default), shadow (log only) or on. See harness/heavy_gpu.py. The override file
    (#1872) wins over the environment: agents keep the .env value of the harness start until the next restart."""
    v = (override("HEAVY_GPU_SCHED") or os.environ.get("HEAVY_GPU_SCHED", "")).strip().lower()
    return v if v in ("shadow", "on") else "off"


GPU_IDLE_PCT = 5.0  # utilization at or below this is idle (ops/job_report.py GPU_IDLE_PCT)


def gpu_idle_slots() -> int:
    """HEAVY_GPU_IDLE_SLOTS (#1181): extra slots of each GPU class, taken only while the GPU is idle (0: none)."""
    v = setting("HEAVY_GPU_IDLE_SLOTS")
    return max(0, int(v)) if v is not None else 0


def gpu_idle_s() -> float:
    """HEAVY_GPU_IDLE_S (#1181): how long the GPU must be idle before a waiting job takes an idle-GPU slot."""
    v = setting("HEAVY_GPU_IDLE_S")
    return max(0.0, v) if v is not None else 60.0


def gpu_idle_mean_pct() -> float | None:
    # HEAVY_GPU_IDLE_MEAN_PCT (#1872): when set, the GPU is idle for an idle-GPU slot when its mean utilization over
    # HEAVY_GPU_IDLE_S is at or below this %. Unset: the utilization must stay <= GPU_IDLE_PCT for all of
    # HEAVY_GPU_IDLE_S. On 12-18 the bursty GPU jobs (frame passes, segment, VLM) left the GPU idle in gaps of a few
    # seconds: a slot waiter saw 60 s without a break in 165 of its 6,108 s with the GPU idle.
    v = setting("HEAVY_GPU_IDLE_MEAN_PCT")
    return max(0.0, v) if v is not None else None


def gpu_quiet(samples: list[tuple[float, float]], since: float, now: float) -> bool:
    # samples: the (time, utilization %) polls of this wait, oldest first, within the last HEAVY_GPU_IDLE_S.
    window = gpu_idle_s()
    if not samples or now - since < window:
        return False
    mean_pct = gpu_idle_mean_pct()
    if mean_pct is None:
        return all(u <= GPU_IDLE_PCT for _, u in samples)
    return sum(u for _, u in samples) / len(samples) <= mean_pct


GPU_UTIL_SHARE_S = 4.0  # #2488: waiting jobs share a utilization sample up to this old (less than POLL)


def gpu_util() -> float | None:
    """Utilization of the first GPU now (%); None without nvidia-smi. #2488: the waiting jobs share one sample
    (DIR/cache/gpu_util.json, at most GPU_UTIL_SHARE_S old), so they do not each call nvidia-smi at each poll."""
    cache = DIR / "cache" / "gpu_util.json"
    try:
        c = json.loads(cache.read_text())
        if 0 <= time.time() - float(c["t"]) < GPU_UTIL_SHARE_S:
            return None if c["util"] is None else float(c["util"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=20).stdout.split()
        util = float(out[0]) if out else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(f".gpu_util.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"t": time.time(), "util": util}))
        tmp.replace(cache)
    except OSError:
        pass
    return util


def take_idle_slot(cls: str, info: dict) -> "Slot | None":
    """An idle-GPU slot of a GPU class (#1181): <cls>.<n>.lock with n after the class's normal slots."""
    n0 = slots().get(cls, slots()["default"])
    for n in range(n0, n0 + gpu_idle_slots()):
        s = Slot(cls, n)
        if s.try_take({**info, "idle_slot": True}):
            return s
    return None


def mem_available() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def holds(held: list[dict] | None = None) -> list[dict]:
    """The active holds, one per (pid, name) though a hold takes many slots: {reason, peak, used}."""
    out: dict = {}
    for h in holders() if held is None else held:
        name = h.get("name") or ""
        if not name.startswith("hold:"):
            continue
        key = (h.get("pid"), name)
        if key in out:
            continue
        peak = h.get("peak_gib")
        if peak is None:
            m = re.search(r"up to (\d+(?:\.\d+)?)\s*GiB", name, re.I)
            peak = float(m.group(1)) if m else None
        used = 0
        if h.get("cgroup"):
            try:
                used = int((CGROUP_ROOT / str(h["cgroup"]).lstrip("/") / "memory.current").read_text())
            except (OSError, ValueError):
                used = 0
        out[key] = {"reason": name.removeprefix("hold:").strip(), "cgroup": str(h.get("cgroup") or ""),
                    "peak": None if peak is None else int(float(peak) * GIB), "used": used,
                    "pass_kinds": list(h.get("pass_kinds") or []), "pass_prio": list(h.get("pass_prio") or []),
                    "block_prio": list(h.get("block_prio") or []),
                    "block_classes": list(h.get("block_classes") or []), "since": h.get("since"),
                    "until": h.get("until")}
    return list(out.values())


def _containers() -> dict[str, list[str]]:
    """The cgroups of the running Docker containers labelled heavy.unit=<unit>, by unit (one docker call)."""
    if not shutil.which("docker"):
        return {}
    try:
        out = subprocess.run(["docker", "ps", "--no-trunc", "--filter", "label=heavy.unit",
                              "--format", '{{.ID}} {{.Label "heavy.unit"}}'],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    by_unit: dict[str, list[str]] = {}
    for line in out.splitlines():
        cid, _, unit = line.partition(" ")
        if cid and unit:
            by_unit.setdefault(unit.strip(), []).append(f"system.slice/docker-{cid}.scope")
    return by_unit


def _current(rel: str) -> int:
    try:
        return int((CGROUP_ROOT / rel.lstrip("/") / "memory.current").read_text())
    except (OSError, ValueError):
        return 0


def running(held: list[dict] | None = None, ctrs: dict[str, list[str]] | None = None) -> list[dict]:
    """The running big heavy jobs (--mem >= 4G or no limit): {unit, limit, used}. limit None: no limit.
    "Used" is the memory.current of the job's scope plus that of its labelled containers. ctrs: _containers()."""
    jobs = [h for h in (holders() if held is None else held)
            if h.get("unit") and h.get("mem") and not (h.get("name") or "").startswith("hold:")]
    jobs = [h for h in jobs if parse_mem(h["mem"]) is None or parse_mem(h["mem"]) >= BIG_MEM]
    ctrs = (_containers() if jobs else {}) if ctrs is None else ctrs
    out = []
    for h in jobs:
        unit = h["unit"]
        used = sum(_current(str(cg.relative_to(CGROUP_ROOT)))
                   for cg in CGROUP_ROOT.glob(f"user.slice/user-*.slice/user@*.service/app.slice/{unit}.scope"))
        used += sum(_current(c) for c in ctrs.get(unit, []))
        out.append({"unit": unit, "limit": parse_mem(h["mem"]), "used": used})
    return out


def reserve() -> dict[str, int]:
    """The reserve of each class (bytes), from HEAVY_RESERVE."""
    out = {}
    for pair in config.HEAVY_RESERVE.split(","):
        name, _, gib = pair.partition("=")
        try:
            if name.strip():
                out[_cls(name)] = int(float(gib) * GIB)
        except ValueError:
            continue
    return out


def one_per_cgroup(hs: list[dict]) -> list[dict]:
    """#1181: holds of the same container (cgroup) count once: the one with the largest declared peak (a hold with no
    declared peak wins: it is the strictest). One reconstructor container builds one build at a time; on 12-08 two
    holds of one container (e3d69129 9 GiB, 47683ac6 12 GiB) kept 21 GiB of RAM."""
    best: dict = {}
    out = []
    for h in hs:
        cg = h.get("cgroup")
        if not cg:
            out.append(h)
            continue
        b = best.get(cg)
        if b is None or (b["peak"] is not None and (h["peak"] is None or h["peak"] > b["peak"])):
            best[cg] = h
    return out + list(best.values())


def passes(h: dict, kind: str | None, prio: str | None) -> bool:
    """A job of this kind and priority passes the hold h (its --pass-kinds or --pass-prio; placeframe #1119)."""
    return bool((kind and kind in h.get("pass_kinds", [])) or (prio and prio in h.get("pass_prio", [])))


def is_big(cls: str, mem: str) -> bool:
    """A big job: --mem >= 4G, no --mem limit, or a class of BIG_CLASSES. Only big jobs are checked for RAM;
    a non-prod job of --mem >= HEAVY_HOLD_SMALL_MIN_GIB also next to a hold with a declared peak (#2140)."""
    need = parse_mem(mem)
    return cls in BIG_CLASSES or need is None or need >= BIG_MEM


def room(cls: str, mem: str, held: list[dict] | None = None, avail: int | None = None,
         kind: str | None = None, prio: str | None = None, paging_s: float = 0.0, info: dict | None = None,
         paging: bool = True, readings: dict | None = None) -> str | None:
    """Why a job of --mem cannot start now next to the active holds and the running big jobs (None: it fits).
    A small job waits for a hold whose --block-prio has its priority; a non-prod one of --mem >=
    HEAVY_HOLD_SMALL_MIN_GIB also for the RAM that holds declared (#2140). paging_s: how long since paging first
    stopped this job (#1975). info: the job's slot info (pid, name, sig: its learned RAM peak, #2102). paging=False:
    no paging check (the re-check under the RAM admission lock). readings: /proc values for ram_measured (tests)."""
    need = parse_mem(mem)
    held = holders() if held is None else held
    hs = [h for h in holds(held) if not passes(h, kind, prio)]
    if fix_1181():
        hs = one_per_cgroup(hs)
    sched_on = _gpu_mode() == "on"
    if sched_on:  # #1906 (13): expired holds drop; a GPU job waits for --block-prio only if --block-classes names it
        from . import heavy_gpu
        hs = [h for h in hs if not heavy_gpu.hold_expired(h) or (h["peak"] is not None and h.get("cgroup"))]
    for h in hs:
        if prio and prio in h.get("block_prio", []):
            if sched_on and not heavy_gpu.hold_blocks(h, cls, prio):
                continue
            return f"{h['reason']} holds the machine; {prio} jobs wait (pass: kinds {h['pass_kinds'] or '-'}, prio {h['pass_prio'] or '-'})"
    declared = [h for h in hs if h["peak"] is not None]
    big = is_big(cls, mem)
    if not big:
        mode = ram_mode()
        if prio == "prod" or not declared or need is None or need < hold_small_min():
            old = None  # a small job: the health gate is enough
        else:
            old = _room_margin(cls, mem, need, [], declared, False, None, avail)
        if mode == "off":
            return old
        # #2141: the measured rule checks small jobs too (12-25 10:54: 3.5-3.9 GiB jobs next to a build hold)
        return _ram_verdict(mode, cls, mem, held, declared, None, avail, info, readings, prio, old, None)
    # placeframe #2140: a small non-prod job of --mem >= HEAVY_HOLD_SMALL_MIN_GIB also waits for the RAM a hold
    # declared (a big build). 3.5-3.9 GiB floor plan and eval jobs next to user build 1e94e1a0 took the RAM of its
    # mapper peak (12-25: 9.5 % RAM available; the health monitor restarted the reconstructor; the build was lost).
    # The margin rule, also with HEAVY_RAM_MAX_FRACTION: --mem + what the holds may still grow (peak - use now)
    # <= MemAvailable - margin. The fraction rule counts max(use now, peaks) and admitted them next to the build.
    for h in hs:
        if h["peak"] is None and "big" in h["reason"].lower():
            return f"{h['reason']} holds the machine (no declared peak); this job is big (--mem {mem})"
    mode = ram_mode()
    ctrs = None if mode == "off" else (
        _containers() if any(h.get("unit") and not (h.get("name") or "").startswith("hold:") for h in held) else {})
    jobs = running(held) if ctrs is None else running(held, ctrs)
    kept, in_reserve = reserve().get(cls), False
    if kept and need is not None:
        same = [h for h in held if h.get("unit", "").startswith(f"heavy-{cls}-") and parse_mem(h.get("mem") or "")]
        if need + sum(parse_mem(h["mem"]) for h in same) <= kept:
            declared = []  # the reserve: the holds' kept room does not count for this class
            in_reserve = bool(hs)  # the job itself must still fit in the free memory now (below)
    frac = ram_max_fraction()
    pg = paging_room(mem, avail=avail, paging_s=paging_s) if paging and (frac is not None or mode != "off") else None
    if frac is not None:  # the RAM rule: every big job, with or without running jobs and holds
        old = pg or _room_fraction(frac, cls, mem, need, jobs, declared, avail)
    else:
        old = _room_margin(cls, mem, need, jobs, declared, in_reserve, kept, avail)
    if mode == "off":
        return old
    return _ram_verdict(mode, cls, mem, held, declared, ctrs, avail, info, readings, prio, old, pg)


_ram_wait_since: dict = {}  # pid -> when the measured rule first said "wait" in this wait (#2141: the wait limit)


def _ram_verdict(mode: str, cls: str, mem: str, held: list[dict], declared: list[dict], ctrs: dict | None,
                 avail: int | None, info: dict | None, readings: dict | None, prio: str | None, old: str | None,
                 pg: str | None) -> str | None:
    """#2102: the measured rule (decides in mode on, logged in mode shadow). old: the old rule's verdict; pg: paging."""
    pid = (info or {}).get("pid")
    now = time.time()
    since = _ram_wait_since.get(pid) if pid is not None else None
    try:
        if mode == "fit":  # #2672: no wait limit; a job waits until it fits
            new, nums = ram_fit(cls, mem, held, declared, ctrs, info=info, readings=readings, prio=prio)
        else:
            new, nums = ram_measured(cls, mem, held, declared, ctrs, avail=avail, info=info, readings=readings,
                                     prio=prio, wait_s=now - since if since else 0.0)
    except Exception as e:  # noqa: BLE001  the new rule must never break a wait; the old rule decides
        print(f"heavy: measured RAM rule failed ({e!r}); the old RAM rule decides (#2102)", file=sys.stderr,
              flush=True)
        return old
    if pid is not None:
        if new is not None:
            _ram_wait_since.setdefault(pid, now)
        elif nums.get("branch") != "wait-limit":
            _ram_wait_since.pop(pid, None)
    if nums.get("branch") != "small":  # a job below HEAVY_RAM_MIN_GIB: no log line (many short jobs)
        try:
            _ram_decision(mode, cls, mem, info, old, pg or new, nums)
        except Exception:  # noqa: BLE001  a log line must never break a wait
            pass
    if nums.get("branch") == "never":
        return new  # #2672: not a wait; heavy exits NOFIT_RC
    return (pg or new) if ram_admits(mode) else old


def _room_margin(cls: str, mem: str, need: int | None, jobs: list[dict], declared: list[dict], in_reserve: bool,
                 kept: int | None, avail: int | None) -> str | None:
    """The margin rule (HEAVY_RAM_MAX_FRACTION unset): --mem + what running big jobs may still take up to their cap
    + the declared peaks of the holds (less their use) <= MemAvailable - HEAVY_MEM_MARGIN_GIB."""
    if not declared and not jobs and not in_reserve:
        return None
    avail = mem_available() if avail is None else avail
    if avail is None:
        return None  # no /proc/meminfo: do not block
    for j in jobs:  # what each running job may still take up to its cap (a job with no limit: unknown, 0)
        j["left"] = 0 if j["limit"] is None else max(0, j["limit"] - j["used"])
    for_jobs = sum(j["left"] for j in jobs)
    for_holds = sum(max(0, h["peak"] - h["used"]) for h in declared)
    free = avail - margin_gib() * GIB
    if (need if need is not None else BIG_MEM) + for_jobs + for_holds <= free:
        return None
    parts = []
    if jobs:
        parts.append("running " + ", ".join(
            f"{j['unit']} " + ("has no limit" if j["limit"] is None else f"may still use {j['left'] / GIB:.1f} GiB")
            for j in jobs))
    if in_reserve:
        parts.append(f"in the {cls} reserve ({kept / GIB:g} GiB; holds not counted)")
    if declared:
        first = declared[0]
        short = re.sub(r"\s*\(.*\)$", "", first["reason"])  # without "(15252 images, up to 21 GiB)"
        parts.append(f"{short} holds up to {first['peak'] / GIB:.0f} GiB"
                     + (f" (+{len(declared) - 1} more holds)" if len(declared) > 1 else ""))
    return ("; ".join(parts) + f"; {avail / GIB:.1f} GiB free, this job needs {mem}"
            + (f" + {for_jobs / GIB:.1f} GiB kept for running jobs" if jobs else "")
            + (f" + {for_holds / GIB:.1f} GiB kept for holds" if declared else "")
            + f" + {margin_gib():g} GiB margin")


def _room_fraction(frac: float, cls: str, mem: str, need: int | None, jobs: list[dict], hs: list[dict],
                   avail: int | None, total: int | None = None) -> str | None:
    """The RAM rule of HEAVY_RAM_MAX_FRACTION (placeframe user rule 12-08: all work together under 90 % of the RAM):
    admit when need + max(used now, reserved) <= frac x MemTotal. "used now": MemTotal - MemAvailable (the whole
    machine). "reserved": the --mem of the running big jobs (their use when they have no limit) plus the declared
    peaks of the holds (in a class reserve, the holds do not count)."""
    total = mem_total() if total is None else total
    avail = mem_available() if avail is None else avail
    if total is None or avail is None:
        return None  # no /proc/meminfo: do not block
    used = total - avail
    reserved = sum(j["used"] if j["limit"] is None else j["limit"] for j in jobs)
    reserved += sum(h["peak"] for h in hs if h["peak"] is not None)
    need_b = need if need is not None else BIG_MEM
    cap = frac * total
    if need_b + max(used, reserved) <= cap:
        return None
    return (f"RAM rule: this job needs {mem} + max(used now {used / GIB:.1f}, reserved by running jobs and holds "
            f"{reserved / GIB:.1f}) GiB > {frac:.0%} of {total / GIB:.1f} GiB ({cap / GIB:.1f} GiB)")


# ------------------------------------------------------------- measured RAM admission (#2102)
# User decision 12-24 (#1906 decision 2). The RAM rules above add the DECLARED --mem of running jobs: in the 24 h shadow
# day of #1906 they kept the GPU idle 20,353 of 22,603 idle-wait seconds (ram + paging) while the machine used 15 of
# 30.4 GiB. The measured rule admits a big job when its expected peak (learned RAM peak x HEAVY_RAM_PEAK_FACTOR, else
# --mem) fits in MemAvailable - HEAVY_RAM_FLOOR_GIB - what running heavy jobs still need to reach their expected peak -
# the declared peaks of holds (less their use). It waits while memory PSI full avg10 >= HEAVY_RAM_PSI_FULL_MAX or swap
# is HEAVY_RAM_SWAP_MAX_PCT used. Paging (HEAVY_SWAP_MBS_MAX) still applies. --mem stays the scope's MemoryMax.
# HEAVY_RAM_ADMIT: off | shadow (log only; the old rule decides) | on. Log: data/heavy/ram/decisions-DAY.jsonl.
MIB = 1024 ** 2


def ram_mode() -> str:
    """HEAVY_RAM_ADMIT (#2102): the override file wins over the environment, which wins over config.py."""
    v = (override("HEAVY_RAM_ADMIT") or os.environ.get("HEAVY_RAM_ADMIT") or config.HEAVY_RAM_ADMIT).strip().lower()
    return v if v in ("shadow", "on", "fit") else "off"


def ram_admits(mode: str | None = None) -> bool:
    """The measured rule (on) or the fit rule (fit, #2672) decides; both check every job, under the admission lock."""
    return (ram_mode() if mode is None else mode) in ("on", "fit")


def ram_cfg() -> dict:
    return {"floor": _num("HEAVY_RAM_FLOOR_GIB", config.HEAVY_RAM_FLOOR_GIB),
            "factor": max(1.0, _num("HEAVY_RAM_PEAK_FACTOR", config.HEAVY_RAM_PEAK_FACTOR)),
            "psi_full_max": _num("HEAVY_RAM_PSI_FULL_MAX", config.HEAVY_RAM_PSI_FULL_MAX),
            "swap_max_pct": _num("HEAVY_RAM_SWAP_MAX_PCT", config.HEAVY_RAM_SWAP_MAX_PCT),
            "nohist_cap": _num("HEAVY_RAM_NOHIST_CAP_GIB", config.HEAVY_RAM_NOHIST_CAP_GIB),
            "min": _num("HEAVY_RAM_MIN_GIB", config.HEAVY_RAM_MIN_GIB),
            "nohist_margin": _num("HEAVY_RAM_NOHIST_MARGIN_GIB", config.HEAVY_RAM_NOHIST_MARGIN_GIB),
            "nohist_fallback": _num("HEAVY_RAM_NOHIST_FALLBACK_GIB", config.HEAVY_RAM_NOHIST_FALLBACK_GIB),
            "wait_max_min": _num("HEAVY_RAM_WAIT_MAX_MIN", config.HEAVY_RAM_WAIT_MAX_MIN),
            "hold_wait": _num("HEAVY_RAM_HOLD_WAIT_GIB", config.HEAVY_RAM_HOLD_WAIT_GIB),
            "reserve": max(0.0, _num("HEAVY_RAM_RESERVE_GIB", config.HEAVY_RAM_RESERVE_GIB)),
            "fit_nohist": (override("HEAVY_RAM_FIT_NOHIST") or os.environ.get("HEAVY_RAM_FIT_NOHIST")
                           or config.HEAVY_RAM_FIT_NOHIST).strip().lower(),
            "urgent": {p.strip().lower() for p in (override("HEAVY_RAM_URGENT_PRIOS") or os.environ.get(
                "HEAVY_RAM_URGENT_PRIOS") or config.HEAVY_RAM_URGENT_PRIOS).split(",") if p.strip()}}


MEMINFO_KEYS = ("MemAvailable", "SwapTotal", "SwapFree", "MemTotal", "MemFree", "Active(file)", "Inactive(file)",
                "KReclaimable", "SwapCached")


def ram_readings() -> dict:
    """MemAvailable, SwapTotal, SwapFree, and for the fit rule (#2672) MemTotal, MemFree, Active(file),
    Inactive(file), KReclaimable, SwapCached (bytes) of /proc/meminfo, and the memory PSI "full avg10" (%)."""
    out: dict = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, v = line.partition(":")
            if k in MEMINFO_KEYS:
                out[k] = int(v.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        for line in Path("/proc/pressure/memory").read_text().splitlines():
            if line.startswith("full"):
                out["psi_full"] = float(dict(x.split("=", 1) for x in line.split()[1:])["avg10"])
    except (OSError, ValueError, KeyError):
        pass
    return out


UNIFIED_TIMEOUT_S = 5.0
UNIFIED_RETRY_S = 600.0  # after a failed nvidia-smi call
_unified: tuple[bool, float] | None = None  # (unified memory, ask again after this monotonic time)


def unified_ram() -> bool:
    """#2736: the GPU uses the system RAM (nvidia-smi gives "[N/A]" as memory.total). One nvidia-smi call per boot: the
    answer is in DIR/cache/unified_ram.json. A failed or slow call, or no nvidia-smi, is not unified memory; it is not
    saved, and this process asks again after UNIFIED_RETRY_S."""
    global _unified
    if _unified and time.monotonic() < _unified[1]:
        return _unified[0]
    cache = DIR / "cache" / "unified_ram.json"
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        boot = ""
    try:
        c = json.loads(cache.read_text())
        if boot and c["boot"] == boot and isinstance(c["unified"], bool):
            _unified = (c["unified"], float("inf"))
            return _unified[0]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        p = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=UNIFIED_TIMEOUT_S)
        totals = [x.strip().lower() for x in p.stdout.splitlines() if x.strip()] if p.returncode == 0 else []
    except (OSError, ValueError, subprocess.SubprocessError):
        totals = []
    na = [t in ("[n/a]", "n/a", "[not supported]") for t in totals]
    if not totals or not all(n or re.fullmatch(r"\d+(\.\d+)?", t) for n, t in zip(na, totals)):
        _unified = (False, time.monotonic() + UNIFIED_RETRY_S)
        return False
    _unified = (all(na), float("inf"))
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(f".unified_ram.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"boot": boot, "unified": _unified[0]}))
        tmp.replace(cache)
    except OSError:
        pass
    return _unified[0]


def gpu_ram() -> dict[str, int] | None:
    """#2736: the GPU memory (bytes) of each heavy unit that is system RAM: {} without unified memory, None when
    nvidia-smi does not give it now. The cgroup numbers of the jobs do not include it."""
    if not unified_ram():
        return {}
    procs = gpu_procs(timeout=UNIFIED_TIMEOUT_S)
    if procs is None or any(p.get("unit") and p.get("unknown") for p in procs):
        return None
    out: dict[str, int] = {}
    for p in procs:
        if p.get("unit"):
            out[p["unit"]] = out.get(p["unit"], 0) + int(p["gib"] * GIB)
    return out


class UnifiedPeak:
    """#2736: the RAM peak of a running job with unified memory: the max over the samples of anon (scope and labelled
    containers) + GPU memory at the same time. Memory that moves from anon to the GPU thus counts once."""

    def __init__(self) -> None:
        self.peak = self.good = self.bad = 0

    def sample(self, unit: str, anon: int, ctrs) -> None:
        if not unified_ram():
            return
        gpu = gpu_ram()
        if gpu is None:
            self.bad += 1
            return
        self.good += 1
        self.peak = max(self.peak, anon + gpu.get(unit, 0)
                        + sum(_anon(f"system.slice/docker-{cid}.scope") for cid in ctrs))

    def mib(self, ended_at_once: bool) -> int | None:
        """What to learn (None: nothing). A peak without most of its GPU samples can be too low: do not learn it."""
        if not unified_ram():
            return None
        if self.good > self.bad:
            return max(1, self.peak // MIB)
        return 1 if ended_at_once else None


def learned_ram(sig: str | None, pk: dict | None = None) -> int | None:
    """The learned RAM peak of a job signature (bytes): the max of its last 10 runs (data/heavy/gpu/peaks.json
    "ram_all", MiB: the anon peak of the scope and its labelled containers). None: no history. The older "ram" key
    (the scope only, since #1906) is not used: a job whose memory is in its containers had a few MiB there.
    #2736: with unified memory only "ram_uma" (with the GPU memory) counts; "ram_all" is too low for a GPU job."""
    if not sig:
        return None
    if pk is None:
        from . import heavy_gpu
        pk = heavy_gpu.peaks()
    key = "ram_uma" if unified_ram() else "ram_all"
    runs = [r for r in ((pk.get(sig) or {}).get(key) or []) if isinstance(r, (int, float)) and r > 0]
    return int(max(runs) * MIB) if runs else None


def ram_expect(sig: str | None, mem: str, c: dict, pk: dict | None = None, coarse: str | None = None,
               used: int | None = None) -> tuple[int, str]:
    """(bytes, source) of the RAM a job is expected to use at its peak: learned peak x factor, at most --mem; no
    history of the signature: that of its script (coarse, #2141); no history at all: for a running job (used: its
    anon now) min(--mem, max(used + HEAVY_RAM_NOHIST_MARGIN_GIB, HEAVY_RAM_NOHIST_FALLBACK_GIB)) (#2141), for a new
    job --mem (with no limit: HEAVY_MEM, at least 4 GiB), at most HEAVY_RAM_NOHIST_CAP_GIB if set."""
    limit = parse_mem(mem)
    learned, what = learned_ram(sig, pk), "learned peak"
    if not learned and coarse:
        learned, what = learned_ram(coarse, pk), "learned peak of the script"
    if learned:
        b, src = int(learned * c["factor"]), f"{what} {learned / GIB:.1f} GiB x {c['factor']:g}"
        if limit is not None and b > limit:
            if learned > limit and unified_ram():  # #2736: MemoryMax does not limit GPU memory
                return learned, f"{what} {learned / GIB:.1f} GiB with GPU memory, above --mem {mem}"
            b, src = limit, src + f", at most --mem {mem}"
        return b, src
    if used is not None and c.get("nohist_fallback", 0) > 0:
        cap = limit if limit is not None else max(BIG_MEM, parse_mem(config.HEAVY_MEM) or BIG_MEM)
        b = max(used + int(c.get("nohist_margin", 0) * GIB), int(c["nohist_fallback"] * GIB))
        if b < cap:
            return b, (f"no history, running: max(used {used / GIB:.1f} + {c.get('nohist_margin', 0):g}, "
                       f"{c['nohist_fallback']:g}) GiB")
    if limit is None:
        return max(BIG_MEM, parse_mem(config.HEAVY_MEM) or BIG_MEM), f"no history, no limit: {config.HEAVY_MEM}"
    if c["nohist_cap"] > 0 and limit > c["nohist_cap"] * GIB:
        return int(c["nohist_cap"] * GIB), f"no history: --mem {mem}, capped at {c['nohist_cap']:g} GiB"
    return limit, f"no history: --mem {mem}"


def _anon(rel: str) -> int:
    """The anon bytes (memory.stat) of a cgroup: the job's own memory, without the file cache."""
    try:
        for line in (CGROUP_ROOT / rel.lstrip("/") / "memory.stat").read_text().splitlines():
            if line.startswith("anon "):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def ram_jobs(held: list[dict], c: dict, ctrs: dict[str, list[str]] | None = None, pk: dict | None = None,
             exclude_pid: int | None = None) -> list[dict]:
    """All running heavy jobs (not holds; small ones too), one per unit: {unit, name, expect, src, used, pending}.
    used: anon of the scope + its labelled containers (#2736: + their GPU memory with unified memory); pending: what it still needs to reach its expected peak."""
    from . import heavy_gpu
    pk = heavy_gpu.peaks() if pk is None else pk
    jobs = [h for h in held if h.get("unit") and not (h.get("name") or "").startswith("hold:")
            and (exclude_pid is None or h.get("pid") != exclude_pid)]
    ctrs = (_containers() if jobs else {}) if ctrs is None else ctrs
    gpu = (gpu_ram() if jobs else {}) or {}  # #2736: no reading: the job seems to need more, so others wait
    out, seen = [], set()
    for h in jobs:
        unit = h["unit"]
        if unit in seen:
            continue
        seen.add(unit)
        cls = str(h.get("slot") or "").split(".")[0] or unit.removeprefix("heavy-").rpartition("-")[0]
        sig = h.get("sig") or heavy_gpu.signature(cls, h.get("name") or "", h.get("cmd") or "")
        used = sum(_anon(str(cg.relative_to(CGROUP_ROOT)))
                   for cg in CGROUP_ROOT.glob(f"user.slice/user-*.slice/user@*.service/app.slice/{unit}.scope"))
        used += sum(_anon(x) for x in ctrs.get(unit, [])) + gpu.get(unit, 0)
        expect, src = ram_expect(sig, h.get("mem") or "", c, pk, heavy_gpu.coarse_signature(cls, h.get("cmd") or ""),
                                 used=used)
        out.append({"unit": unit, "name": h.get("name") or (h.get("cmd") or "")[:60], "expect": expect, "src": src,
                    "used": used, "pending": max(0, expect - used)})
    return out


def ram_measured(cls: str, mem: str, held: list[dict], declared: list[dict], ctrs: dict | None = None,
                 avail: int | None = None, info: dict | None = None, readings: dict | None = None,
                 pk: dict | None = None, prio: str | None = None, wait_s: float = 0.0) -> tuple[str | None, dict]:
    """The measured RAM rule (#2102): (why the job waits, or None; the numbers in GiB for the log). nums["branch"]
    (#2141): what decided: small (expected peak < HEAVY_RAM_MIN_GIB), psi, swap, urgent (a HEAVY_RAM_URGENT_PRIOS job:
    MemAvailable - floor only), room (the full rule), wait-limit (after HEAVY_RAM_WAIT_MAX_MIN minutes of a RAM
    wait: MemAvailable - floor - running jobs - at most HEAVY_RAM_HOLD_WAIT_GIB for holds, #2221). wait_s: how long
    the measured rule has said wait for this job."""
    c = ram_cfg()
    r = ram_readings() if readings is None else readings
    avail = r.get("MemAvailable") if avail is None else avail
    if avail is None:
        return None, {}  # no /proc/meminfo: do not block
    info = info or {}
    from . import heavy_gpu
    pk = heavy_gpu.peaks() if pk is None else pk
    sig = info.get("sig") or heavy_gpu.signature(cls, info.get("name") or "", info.get("cmd") or "")
    need, src = ram_expect(sig, mem, c, pk, heavy_gpu.coarse_signature(cls, info.get("cmd") or ""))
    g = lambda b: round(b / GIB, 2)  # noqa: E731
    if need < c["min"] * GIB:
        return None, {"need": g(need), "src": src, "avail": g(avail), "branch": "small"}
    jobs = ram_jobs(held, c, ctrs, pk, exclude_pid=info.get("pid"))
    for_jobs = sum(j["pending"] for j in jobs)
    for_holds = sum(max(0, h["peak"] - h["used"]) for h in declared)
    floor = c["floor"] * GIB
    left = avail - floor - for_jobs - for_holds
    swap_total, swap_free = r.get("SwapTotal") or 0, r.get("SwapFree")
    swap_pct = 100.0 * (swap_total - swap_free) / swap_total if swap_total and swap_free is not None else None
    psi = r.get("psi_full")
    nohist = sum(1 for j in jobs if j["src"].startswith("no history, running"))
    nums = {"need": g(need), "src": src, "avail": g(avail), "floor": c["floor"], "for_jobs": g(for_jobs),
            "for_holds": g(for_holds), "room": g(left), "psi_full": psi,
            "swap_pct": None if swap_pct is None else round(swap_pct, 1), "jobs": len(jobs), "nohist_jobs": nohist,
            "wait_s": round(wait_s), "branch": "room"}
    if psi is not None and c["psi_full_max"] > 0 and psi >= c["psi_full_max"]:
        nums["branch"] = "psi"
        return (f"RAM (measured, #2102): memory pressure full {psi:.0f}% >= {c['psi_full_max']:g}% "
                f"(HEAVY_RAM_PSI_FULL_MAX)"), nums
    if swap_pct is not None and c["swap_max_pct"] > 0 and swap_pct >= c["swap_max_pct"]:
        nums["branch"] = "swap"
        return (f"RAM (measured, #2102): swap {swap_pct:.0f}% used >= {c['swap_max_pct']:g}% "
                f"(HEAVY_RAM_SWAP_MAX_PCT)"), nums
    if prio and prio in c["urgent"]:  # #2141: smaller jobs can not starve a prod job; the placeframe #2140 rule
        nums["branch"] = "urgent"     # also lets prod jobs pass the holds
        if need <= avail - floor:
            return None, nums
        return (f"RAM (measured, #2102): this {prio} job needs {need / GIB:.1f} GiB ({src}); "
                f"{avail / GIB:.1f} available - {c['floor']:g} floor (HEAVY_RAM_FLOOR_GIB)"), nums
    if need <= left:
        return None, nums
    # #2221: after the wait limit the running jobs still count (12-26 04:17: two 3.4 GiB GPU jobs would start while
    # running jobs needed 5-11 GiB more; CRITICAL at 04:28). A hold counts at most HEAVY_RAM_HOLD_WAIT_GIB of what
    # it may still grow: 360 of 387 jobs that started next to a build hold while this rule said wait kept
    # MemAvailable >= 6 GiB for their whole run.
    hold_wait = min(for_holds, int(max(0.0, c["hold_wait"]) * GIB))
    if c["wait_max_min"] > 0 and wait_s >= c["wait_max_min"] * 60 and need <= avail - floor - for_jobs - hold_wait:
        nums["branch"] = "wait-limit"
        nums["for_holds_wait"] = g(hold_wait)
        return None, nums
    growing = sorted((j for j in jobs if j["pending"] > 0), key=lambda j: -j["pending"])[:3]
    return (f"RAM (measured, #2102): this job needs {need / GIB:.1f} GiB ({src}); room {left / GIB:.1f} GiB = "
            f"{avail / GIB:.1f} available - {c['floor']:g} floor (HEAVY_RAM_FLOOR_GIB) - {for_jobs / GIB:.1f} for "
            f"running jobs to reach their peaks"
            + (" (" + ", ".join(f"{j['unit']} {j['pending'] / GIB:.1f}" for j in growing) + ")" if growing else "")
            + f" - {for_holds / GIB:.1f} for holds"), nums


# ------------------------------------------------------------- physical RAM fit (#2672)
# User 12-30: "Queue jobs that don't fit in physical RAM and reduce/eliminate swap usage." The rules above admitted
# jobs that pushed the services into swap (8.1 TB swapped out in 24 days): the margin rule (the default before) checked
# only jobs of --mem >= 4G and counted a running job with no limit as 0; the measured rule was only in shadow mode,
# gave up after HEAVY_RAM_WAIT_MAX_MIN and counted a running job without history as its use + 1 GiB.
RAM_NEVER = "RAM (fit, #2672): this job can never fit"


def ram_resident(r: dict) -> int | None:
    """The memory that is resident and that the kernel can not drop (bytes): MemTotal - MemFree - the file cache
    (Active(file) + Inactive(file)) - reclaimable kernel memory - SwapCached (pages that are also in swap). So: anon,
    shmem, unreclaimable kernel memory and driver memory. What is in swap does not count (it is not in RAM)."""
    try:
        return max(0, r["MemTotal"] - r["MemFree"] - r["Active(file)"] - r["Inactive(file)"]
                   - r.get("KReclaimable", 0) - r.get("SwapCached", 0))
    except (KeyError, TypeError):
        if r.get("MemTotal") and r.get("MemAvailable") is not None:
            return r["MemTotal"] - r["MemAvailable"]  # an older kernel or a test: what MemAvailable does not count
        return None


def _fit_parts(held: list[dict], declared: list[dict], c: dict, ctrs: dict | None = None, pk: dict | None = None,
               exclude_pid: int | None = None) -> tuple[list[dict], int, int]:
    """(running jobs, what they may still take to reach their expected peaks, what holds may still take) (#2672).
    A running job with no history keeps its full --mem unless HEAVY_RAM_FIT_NOHIST=used (the #2141 estimate).
    A hold keeps its declared peak less the anon memory of its cgroup now."""
    cj = c if c["fit_nohist"] == "used" else {**c, "nohist_fallback": 0.0}
    jobs = ram_jobs(held, cj, ctrs, pk, exclude_pid=exclude_pid)
    for_holds = sum(max(0, h["peak"] - (_anon(h["cgroup"]) if h.get("cgroup") else 0)) for h in declared)
    return jobs, sum(j["pending"] for j in jobs), for_holds


def ram_fit(cls: str, mem: str, held: list[dict], declared: list[dict], ctrs: dict | None = None,
            info: dict | None = None, readings: dict | None = None, pk: dict | None = None,
            prio: str | None = None) -> tuple[str | None, dict]:
    """The physical RAM fit rule (#2672): (why the job waits, or None; the numbers in GiB for the log).
    A job starts when its expected peak (ram_expect: learned peak x factor, at most --mem; no history: --mem)
    <= MemTotal - HEAVY_RAM_RESERVE_GIB - resident memory now (ram_resident) - what running heavy jobs may still take
    to reach their expected peaks - what holds with a declared peak may still take (_fit_parts). Swap is never room.
    No time limit: a job waits until it fits. HEAVY_RAM_URGENT_PRIOS (prod) jobs need only MemTotal - reserve -
    resident. A job whose expected peak is above MemTotal - reserve can never fit: branch "never" (heavy exits
    NOFIT_RC; holds are exempt). PSI and the swap % still stop admissions.
    nums["branch"]: small, never, psi, swap, urgent, room."""
    c = ram_cfg()
    r = ram_readings() if readings is None else readings
    total = r.get("MemTotal") or mem_total()
    resident = ram_resident({**r, "MemTotal": total}) if total else None
    if not total or resident is None:
        return None, {}  # no /proc/meminfo: do not block
    info = info or {}
    from . import heavy_gpu
    pk = heavy_gpu.peaks() if pk is None else pk
    sig = info.get("sig") or heavy_gpu.signature(cls, info.get("name") or "", info.get("cmd") or "")
    need, src = ram_expect(sig, mem, c, pk, heavy_gpu.coarse_signature(cls, info.get("cmd") or ""))
    g = lambda b: round(b / GIB, 2)  # noqa: E731
    cap = total - int(c["reserve"] * GIB)
    if need < c["min"] * GIB:
        return None, {"need": g(need), "src": src, "branch": "small"}
    if need > cap and not str(info.get("name") or "").startswith("hold:"):
        return (f"{RAM_NEVER}: it needs {need / GIB:.1f} GiB ({src}) > {cap / GIB:.1f} GiB = MemTotal "
                f"{total / GIB:.1f} - reserve {c['reserve']:g} (HEAVY_RAM_RESERVE_GIB). Run it on Colab (heavy --class "
                f"colab) or Vast.ai, or use a smaller batch and a smaller --mem"), \
            {"need": g(need), "src": src, "total": g(total), "reserve": c["reserve"], "branch": "never"}
    jobs, for_jobs, for_holds = _fit_parts(held, declared, c, ctrs, pk, exclude_pid=info.get("pid"))
    free = cap - resident
    left = free - for_jobs - for_holds
    swap_total, swap_free = r.get("SwapTotal") or 0, r.get("SwapFree")
    swap_used = swap_total - swap_free if swap_total and swap_free is not None else None
    swap_pct = 100.0 * swap_used / swap_total if swap_used is not None else None
    psi = r.get("psi_full")
    nums = {"need": g(need), "src": src, "total": g(total), "reserve": c["reserve"], "resident": g(resident),
            "for_jobs": g(for_jobs), "for_holds": g(for_holds), "room": g(left), "psi_full": psi,
            "swap_used": None if swap_used is None else g(swap_used), "jobs": len(jobs), "branch": "room"}
    if psi is not None and c["psi_full_max"] > 0 and psi >= c["psi_full_max"]:
        nums["branch"] = "psi"
        return (f"RAM (fit, #2672): memory pressure full {psi:.0f}% >= {c['psi_full_max']:g}% "
                f"(HEAVY_RAM_PSI_FULL_MAX)"), nums
    if swap_pct is not None and c["swap_max_pct"] > 0 and swap_pct >= c["swap_max_pct"]:
        nums["branch"] = "swap"
        return (f"RAM (fit, #2672): swap {swap_pct:.0f}% used >= {c['swap_max_pct']:g}% "
                f"(HEAVY_RAM_SWAP_MAX_PCT)"), nums
    head = (f"{total / GIB:.1f} MemTotal - {c['reserve']:g} reserve (HEAVY_RAM_RESERVE_GIB) - {resident / GIB:.1f} "
            f"resident now")
    if prio and prio in c["urgent"]:  # #2141: smaller jobs can not starve a prod job; it must still fit in RAM
        nums["branch"] = "urgent"
        if need <= free:
            return None, nums
        return (f"RAM (fit, #2672): this {prio} job needs {need / GIB:.1f} GiB ({src}); room {free / GIB:.1f} GiB = "
                f"{head}; it waits until the job fits in RAM"), nums
    if need <= left:
        return None, nums
    growing = sorted((j for j in jobs if j["pending"] > 0), key=lambda j: -j["pending"])[:3]
    return (f"RAM (fit, #2672): this job needs {need / GIB:.1f} GiB ({src}); room {left / GIB:.1f} GiB = {head} - "
            f"{for_jobs / GIB:.1f} for running jobs to reach their peaks"
            + (" (" + ", ".join(f"{j['unit']} {j['pending'] / GIB:.1f}" for j in growing) + ")" if growing else "")
            + f" - {for_holds / GIB:.1f} for holds; it waits until the job fits in RAM"), nums


def ram_fit_status() -> str:
    """One line for heavy status: the room of the fit rule now (#2672)."""
    try:
        r, c = ram_readings(), ram_cfg()
        total = r.get("MemTotal") or mem_total()
        resident = ram_resident(r)
        if not total or resident is None:
            return "RAM fit (#2672): no /proc/meminfo"
        held = holders()
        hs = [h for h in holds(held) if h["peak"] is not None]
        _, for_jobs, for_holds = _fit_parts(held, one_per_cgroup(hs) if fix_1181() else hs, c)
        cap = total - c["reserve"] * GIB
        swap = (r.get("SwapTotal") or 0) - (r.get("SwapFree") or 0)
        return (f"RAM fit (#2672): room for a new job {(cap - resident - for_jobs - for_holds) / GIB:.1f} GiB = "
                f"{total / GIB:.1f} MemTotal - {c['reserve']:g} reserve - {resident / GIB:.1f} resident - "
                f"{for_jobs / GIB:.1f} for running jobs to reach their peaks - {for_holds / GIB:.1f} for holds; "
                f"{swap / GIB:.1f} GiB in swap (not room); a job over {cap / GIB:.1f} GiB can never fit and fails")
    except Exception as e:  # noqa: BLE001  status must not fail on this part
        return f"RAM fit (#2672): ? ({e})"


def ram_dir() -> Path:
    return DIR / "ram"


_ram_last: dict = {}  # pid -> (old waits, new waits) of the last logged decision (one waiter per heavy process)


def _ram_decision(mode: str, cls: str, mem: str, info: dict | None, old: str | None, new: str | None,
                  nums: dict) -> None:
    """Log a change of the (old rule, measured rule) verdicts of a waiting big job (ram/decisions-DAY.jsonl). In
    shadow mode a line with old waiting and new None is a job the measured rule would have started then."""
    info = info or {}
    pid = info.get("pid")
    key = (old is not None, new is not None, nums.get("branch"))
    if pid is None or _ram_last.get(pid) == key:
        return
    _ram_last[pid] = key
    now = time.time()
    rec = {"t": round(now, 1), "mode": mode, "pid": pid, "cls": cls, "mem": mem, "name": info.get("name") or
           (info.get("cmd") or "")[:80], "sig": info.get("sig"), "prio": info.get("prio"), "old": old, "new": new,
           **nums}
    try:
        ram_dir().mkdir(parents=True, exist_ok=True)
        with (ram_dir() / f"decisions-{time.strftime('%Y%m%d', time.gmtime(now))}.jsonl").open("a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


class ram_admit_lock:
    """One RAM admission at a time (mode on): the measured re-check and the slot take run under this flock, so the
    next waiter sees the new job (its expected peak counts as pending) before it checks."""

    def __enter__(self):
        ram_dir().mkdir(parents=True, exist_ok=True)
        self.f = open(ram_dir() / "admit.lock", "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.f.close()


def swap_mbs_max() -> float:
    """HEAVY_SWAP_MBS_MAX: the swap traffic (in + out, MB/s) at which big jobs wait (placeframe #807); 0: off."""
    try:
        return float(os.environ.get("HEAVY_SWAP_MBS_MAX", "32"))
    except ValueError:
        return 32.0


_swap_last: tuple[float, int] | None = None  # (monotonic time, pages swapped in + out) of the last sample


def _swap_pages() -> int | None:
    try:
        v = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines() if line.startswith("pswp"))
        return int(v["pswpin"]) + int(v["pswpout"])
    except (OSError, ValueError, KeyError):
        return None


def swap_rate(sample_s: float = 1.0) -> float | None:
    """Swap traffic now, MB/s (pages in + out of /proc/vmstat). A waiting job polls every POLL s: then the rate is
    the mean since its last check; else (first check, or an old sample) a sample of sample_s."""
    global _swap_last
    now, pages = time.monotonic(), _swap_pages()
    if pages is None:
        return None
    if _swap_last is None or not 0.5 <= now - _swap_last[0] <= 60:
        time.sleep(sample_s)
        _swap_last = (now, pages)
        now, pages = time.monotonic(), _swap_pages()
        if pages is None:
            return None
    t0, p0 = _swap_last
    _swap_last = (now, pages)
    return max(0, pages - p0) * os.sysconf("SC_PAGE_SIZE") / 1e6 / max(now - t0, 1e-3)


def swap_headroom_gib() -> float:
    """HEAVY_SWAP_HEADROOM_GIB (#1975): paging does not stop a big job when MemAvailable - --mem >= this; 0: off."""
    return _num("HEAVY_SWAP_HEADROOM_GIB", 8.0)


def swap_wait_max_s() -> float:
    """HEAVY_SWAP_WAIT_MAX_S (#1975): after a job has waited this long since paging first stopped it, paging does
    not stop it again (the RAM rule still does); 0: off."""
    return _num("HEAVY_SWAP_WAIT_MAX_S", 1800.0)


def paging_room(mem: str, rate: float | None = None, avail: int | None = None, paging_s: float = 0.0) -> str | None:
    """Why a big job waits while the machine pages (placeframe #807): MemAvailable does not count what the services
    keep in swap, so the RAM rule alone admits jobs that push them out and page them back in. None: not paging.
    #1975 (12-21: 3 GPU jobs waited 2.5 h at 60-95 MB/s with 22 of 30 GiB available, the GPU idle): the traffic was
    swap-in of old pages and reclaim for failed high-order allocations (compaction), not a RAM shortage. So the
    job starts when MemAvailable - --mem >= HEAVY_SWAP_HEADROOM_GIB, or when it has waited HEAVY_SWAP_WAIT_MAX_S
    since paging first stopped it (paging_s): no job waits for paging for ever."""
    limit = swap_mbs_max()
    if limit <= 0:
        return None
    rate = swap_rate() if rate is None else rate
    if rate is None or rate < limit:
        return None
    head, cap = swap_headroom_gib(), swap_wait_max_s()
    need = parse_mem(mem)
    avail = mem_available() if avail is None else avail
    if head > 0 and avail is not None and avail - (need if need is not None else BIG_MEM) >= head * GIB:
        return None
    if cap > 0 and paging_s >= cap:
        return None
    return (f"the machine pages: swap in + out {rate:.0f} MB/s >= {limit:g} MB/s (HEAVY_SWAP_MBS_MAX); this job needs "
            f"{mem}" + (f", {avail / GIB:.1f} GiB available (starts at {head:g} GiB left, HEAVY_SWAP_HEADROOM_GIB)"
                        if head > 0 and avail is not None else "")
            + (f"; paging wait {paging_s / 60:.0f} of {cap / 60:.0f} min (HEAVY_SWAP_WAIT_MAX_S)" if cap > 0 else ""))


# ------------------------------------------------------------- priority and GPU memory (placeframe #786)
PRIOS = {"low": 0, "normal": 1, "prod": 2}
GPU_CLASSES = ("gpu", SHORT_GPU_CLASS)


def prio_name(p: str | None) -> str:
    p = (p or os.environ.get("HEAVY_PRIO") or "normal").strip().lower()
    return p if p in PRIOS else "normal"


def first_env() -> bool:
    """placeframe work item 2515 (user 12-29: phone uploads first): HEAVY_FIRST=1 marks a job of the first upload
    source (placeframe job.source_order). Within its priority it goes before the waiters without the mark."""
    return os.environ.get("HEAVY_FIRST", "").strip() == "1"


# placeframe work item 2523: ONE rank scale for every rule that compares priorities: slot order (ahead), the slot
# yield (yield_to), GPU memory preemption (gpu_yield, heavy_gpu queue/victims/prod_preempt) and the compute yield
# (heavy_gpu, #2509). Before, each rule had its own scale, and one commit mixed two of them (c987633).
# Order (highest first): phone prod (prod + "first", HEAVY_FIRST of #2515) > other prod = containers (localizer,
# reconstructor) = build holds > normal (default) > low. Test runs (app suite, workflow checks; #2527) run as --prio low
# in their own class, so they rank below production and user-facing jobs.
RANK_STEP = 2  # 2 steps per priority: the "first" mark is +1 inside its priority, below the next priority


def rank(job, first: bool = True) -> int:
    """The rank of a job on the one scale. job: a --prio name, or a dict of a job, waiter, holder or GPU process
    ("prio", "first"); a dict with a true "container" or "hold" ranks as prod (a GPU container or a build hold).
    first=False: the rank of the priority only, for the rules that the first mark does not change."""
    if job is None or isinstance(job, str):
        p, f = job, False
    elif job.get("container") or job.get("hold"):
        p, f = "prod", False
    else:
        p, f = job.get("prio"), bool(job.get("first"))
    return RANK_STEP * PRIOS.get(str(p or "normal").lower(), PRIOS["normal"]) + (1 if first and f else 0)


def outranks(a, b, first: bool = True) -> bool:
    """True: job a goes before job b (a higher rank; see rank()). Equal ranks: neither outranks the other."""
    return rank(a, first) > rank(b, first)


def is_prod(job) -> bool:
    """A job of the top priority (prod, a container, a build hold): no lower rank can make it wait or stop."""
    return not outranks("prod", job, first=False)


def ahead(cls: str, prio: str, pid: int | None = None, first: bool | None = None) -> str | None:
    """Why a job of prio must not start: a job of a higher priority waits for the same class, or (work item 2515) a
    job of the same priority with the "first" mark waits and this job has none (None: none). first: this job's
    mark (None: HEAVY_FIRST of the environment). No running job is stopped for a first job."""
    own = {"prio": prio, "first": first_env() if first is None else first}
    for w in waiting():
        if w.get("class") == cls and w.get("pid") != pid and outranks(w, own):
            what = f"a {w.get('prio') or 'normal'}" + (" first-source" if w.get("first") else "")
            return f"{what} job waits for the {cls} class first: {w.get('who')} ({w.get('name') or w.get('cmd', '')[:60]})"
    return None


def yield_to(cls: str, prio: str, pid: int | None = None) -> dict | None:
    """The prod job that a running job of prio must yield to: it has waited for a slot of cls (not for memory or
    the gate) for HEAVY_YIELD_S or longer (None: no yield). prod jobs never yield. Only the newest running non-prod
    job of the class yields (one slot for one waiter; the next one yields at a later check if still needed)."""
    after = float(os.environ.get("HEAVY_YIELD_S", "60") or 0)
    if is_prod(prio) or after <= 0:
        return None
    now = time.time()
    for w in waiting():
        if (w.get("class") == cls and is_prod(w.get("prio")) and w.get("blocked") == "slot"
                and now - float(w.get("waits_since") or now) >= after):
            others = [h for h in holders(cls) if h.get("prio") in PRIOS and not is_prod(h.get("prio"))
                      and not h.get("idle_slot")]
            newest = max(others, key=lambda h: (-rank(h), h.get("since") or 0), default=None)
            if pid is None or newest is None or newest.get("pid") == pid:
                return w
    return None


def _num(name: str, default: float) -> float:
    v = setting(name)
    return max(0.0, v) if v is not None else default


def yield_backoff_s(k: int) -> float:
    """The wait before the rerun after yield k (#1842): HEAVY_YIELD_BACKOFF_S x 2^(k-1), at most
    HEAVY_YIELD_BACKOFF_MAX_S (0: no back-off)."""
    first = _num("HEAVY_YIELD_BACKOFF_S", 60.0)
    if first <= 0 or k <= 0:
        return 0.0
    return min(first * 2 ** min(k - 1, 30), _num("HEAVY_YIELD_BACKOFF_MAX_S", 900.0))


def yield_reset_s() -> float:
    """HEAVY_YIELD_RESET_S (#1842): a run this long before a yield starts the back-off count again at yield 1."""
    return _num("HEAVY_YIELD_RESET_S", 1800.0)


def yield_steady_s() -> float:
    """HEAVY_YIELD_STEADY_S (#1842): after a yield, a GPU job reruns only when its GPU memory fits this long."""
    return _num("HEAVY_YIELD_STEADY_S", 60.0)


def _backoff_wait(cls: str, info: dict, k: int, waits: dict | None = None) -> None:
    """Wait yield_backoff_s(k) before the rerun after yield k (#1842); heavy status shows it as a wait."""
    delay = yield_backoff_s(k)
    if delay <= 0:
        return
    msg = f"back-off: waits {delay:.0f} s after yield {k} before the rerun (#1842)"
    print(f"heavy: {msg}", file=sys.stderr, flush=True)
    start = time.time()
    end = start + delay
    try:
        while (left := end - time.time()) > 0:
            _say_wait({**info, "blocked": "backoff", "yields": k, "backoff_s": delay}, cls, f"{msg}; {left:.0f} s left")
            time.sleep(min(POLL, left))
    finally:
        _say_wait(info, cls, None)
        if waits is not None:
            w = waits.setdefault("waits", {})
            w["backoff"] = w.get("backoff", 0.0) + max(0.0, time.time() - start)


def gpu_free_gib() -> float | None:
    """Free memory of the first GPU now (GiB); None without nvidia-smi."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=20).stdout.split()
        return float(out[0]) / 1024 if out else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _gpu_need(gpu_mem: float | None) -> float:
    """--gpu-mem (or HEAVY_GPU_MEM_GIB) + HEAVY_GPU_MARGIN_GIB."""
    need = gpu_mem if gpu_mem is not None else float(os.environ.get("HEAVY_GPU_MEM_GIB", "4.5"))
    return need + float(os.environ.get("HEAVY_GPU_MARGIN_GIB", "1"))


def gpu_room(cls: str, gpu_mem: float | None, prio: str = "normal", extra: float = 0.0) -> str | None:
    """Why a job of a GPU class cannot start for GPU memory (None: it fits, or not a GPU class, or no GPU info).
    A job that is not prod also leaves the GPU memory kept for production builds free (#897). extra (#1872): GiB
    more to keep free (the declared GPU memory that running jobs do not use yet)."""
    if cls not in GPU_CLASSES:
        return None
    need = _gpu_need(gpu_mem)
    kept, kept_why = (0.0, "") if prio == "prod" else build_gpu_kept()
    free = gpu_free_gib()
    if free is None or free >= need + kept + extra:
        return None
    return (f"GPU memory: {free:.1f} GiB free, this job needs {need:.1f} GiB (--gpu-mem + margin)"
            + (f" + {kept:.1f} GiB kept for production builds ({kept_why})" if kept else "")
            + (f" + {extra:.1f} GiB declared by running jobs" if extra else ""))


def gpu_pending_gib(procs: list[dict] | None = None, held: list[dict] | None = None) -> tuple[float, str]:
    # (#1872) The GPU memory that running jobs of the GPU classes declared (--gpu-mem, else HEAVY_GPU_MEM_GIB) and do
    # not use now: a job that has just started, or is between its GPU steps, takes it later. An idle-GPU slot keeps it
    # free, so a job does not start into memory that a running job (or pf-edge-gpu next to them) will need.
    held = holders() if held is None else held
    jobs = [h for h in held if str(h.get("slot", "")).split(".")[0] in GPU_CLASSES and h.get("unit")
            and not (h.get("name") or "").startswith("hold:")]
    if not jobs:
        return 0.0, ""
    procs = gpu_procs() if procs is None else procs
    if procs is None:
        return 0.0, ""
    use: dict = {}
    for p in procs:
        if p.get("unit"):
            use[p["unit"]] = use.get(p["unit"], 0.0) + p["gib"]
    default = float(os.environ.get("HEAVY_GPU_MEM_GIB", "4.5"))
    parts, total = [], 0.0
    for h in jobs:
        declared = float(h["gpu_mem"]) if isinstance(h.get("gpu_mem"), (int, float)) else default
        left = max(0.0, declared - use.get(h["unit"], 0.0))
        if left > 0:
            total += left
            parts.append(f"{h.get('name') or h.get('cmd', '')[:40]} {left:.1f} GiB")
    return total, ", ".join(parts)


# ------------------------------------------------------------- GPU memory of each process (#897)
def gpu_procs(timeout: float = 20) -> list[dict] | None:
    """The processes that use GPU memory now: {pid, gib, cgroup, unit (heavy job), container (name), name}, and
    "unknown": True when nvidia-smi gives no number for the process (gib is 0).
    None without nvidia-smi. A process of a container labelled heavy.unit counts for that heavy job."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    procs = []
    for line in out.stdout.splitlines():
        pid, _, mib = (x.strip() for x in line.partition(","))
        if not pid.isdigit():
            continue
        unknown = {}
        try:
            gib = float(mib) / 1024
        except ValueError:
            gib, unknown = 0.0, {"unknown": True}
        cg = ""
        try:
            for ln in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
                if ln.startswith("0::"):
                    cg = ln[3:]
        except OSError:
            pass
        try:
            name = Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            name = "?"
        m = re.search(r"/(heavy-[a-z0-9-]+-\d+)\.scope", cg)
        procs.append({"pid": int(pid), "gib": gib, "cgroup": cg, "unit": m.group(1) if m else None,
                      "container": None, "name": name, **unknown})
    ids = {m.group(1): p for p in procs if (m := re.search(r"docker-([0-9a-f]{12,64})\.scope", p["cgroup"]))}
    if ids and shutil.which("docker"):
        ps = _docker_ps(set(ids))
        names = {}
        for line in ps.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                names[parts[0]] = (parts[1], parts[2] if len(parts) > 2 else None)
        for p in procs:
            m = re.search(r"docker-([0-9a-f]{12,64})\.scope", p["cgroup"])
            if m and m.group(1) in names:
                p["container"], label = names[m.group(1)]
                p["unit"] = p["unit"] or label
    return procs


_PS_CACHE: tuple[float, frozenset, str] = (0.0, frozenset(), "")


def _docker_ps(ids: set) -> str:
    """`docker ps` names and heavy.unit labels; cached 15 s while the same containers use the GPU (#1906: the GPU
    monitor reads the GPU processes each second)."""
    global _PS_CACHE
    t, known, out = _PS_CACHE
    if time.time() - t < 15 and set(ids) <= known:
        return out
    try:
        out = subprocess.run(["docker", "ps", "--no-trunc", "--format", '{{.ID}} {{.Names}} {{.Label "heavy.unit"}}'],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    _PS_CACHE = (time.time(), frozenset(line.split()[0] for line in out.splitlines() if line.split()), out)
    return out


def gpu_build_reserve_gib() -> float:
    """HEAVY_GPU_BUILD_RESERVE_GIB (#897): GPU memory kept for production builds at all times (0: off)."""
    v = setting("HEAVY_GPU_BUILD_RESERVE_GIB")
    return max(0.0, v) if v is not None else 0.0


def prod_containers() -> list[str]:
    return [c.strip() for c in os.environ.get("HEAVY_GPU_PROD_CONTAINERS", "").split(",") if c.strip()]


def gpu_holds(held: list[dict] | None = None) -> list[dict]:
    """The holds in a GPU stage: they hold or wait for slots of a GPU class (one per pid)."""
    out: dict = {}
    for h in (holders() if held is None else held):
        if (h.get("name") or "").startswith("hold:") and str(h.get("slot", "")).split(".")[0] in GPU_CLASSES:
            out.setdefault(h.get("pid"), h)
    for w in waiting():
        if (w.get("name") or "").startswith("hold:") and w.get("class") in GPU_CLASSES:
            out.setdefault(w.get("pid"), w)
    return list(out.values())


def build_gpu_used(procs: list[dict] | None, held: list[dict] | None = None) -> float:
    """GiB of GPU memory that the production builds use now: the processes of HEAVY_GPU_PROD_CONTAINERS and of the
    "cgroup" of the holds in a GPU stage."""
    ctrs = set(prod_containers())
    cgs = [str(h["cgroup"]).rstrip("/") for h in gpu_holds(held) if h.get("cgroup")]
    return sum(p["gib"] for p in procs or []
               if p.get("container") in ctrs or any(p.get("cgroup", "").startswith(c) for c in cgs))


def build_gpu_kept(procs: list[dict] | None = None, held: list[dict] | None = None) -> tuple[float, str]:
    """(GiB of GPU memory kept free for production builds now, why). need = max(the measured reserve, "gpu_gib" of
    the holds in a GPU stage); kept = max(0, need - what the builds' processes use now). #2357: the reserve is the
    builds' measured peak + margin, at least the floor, at most HEAVY_GPU_BUILD_RESERVE_GIB (heavy_gpu.build_reserve)."""
    if gpu_build_reserve_gib() <= 0:
        reserve, rwhy = 0.0, ""
    else:
        from . import heavy_gpu
        reserve, rwhy = heavy_gpu.build_reserve()
    hs = gpu_holds(held)
    declared = [float(h["gpu_gib"]) for h in hs if isinstance(h.get("gpu_gib"), (int, float))]
    need = max([reserve, *declared])
    if need <= 0:
        return 0.0, ""
    procs = gpu_procs() if procs is None else procs
    used = build_gpu_used(procs, held)
    kept = max(0.0, need - used)
    why = (f"need {need:.1f} GiB" + (f" (reserve {reserve:.1f}: {rwhy}" + (f"; holds {max(declared):.1f}" if declared
                                                                         else "") + ")")
           + f", the builds use {used:.1f} GiB now")
    return kept, why


def gpu_yield(cls: str, prio: str, pid: int | None = None) -> str | None:
    """Why the running gpu job (pid) must stop and run again later for production GPU memory (None: it may run on).
    The free GPU memory is below what is kept for the builds plus the need of prod gpu jobs that waited HEAVY_YIELD_S
    for GPU memory. Only the job with the lowest priority, newest first, that uses GPU memory now yields (one at each
    check; the next one at a later check if still needed)."""
    if cls not in GPU_CLASSES or is_prod(prio):
        return None
    after = float(os.environ.get("HEAVY_YIELD_S", "60") or 0)
    now = time.time()
    waiters = [w for w in waiting() if w.get("class") == cls and is_prod(w.get("prio"))
               and w.get("blocked") == "gpu-mem" and after > 0 and now - float(w.get("since") or now) >= after]
    held = holders()
    declared = [h.get("gpu_gib") for h in gpu_holds(held)]
    if not waiters and gpu_build_reserve_gib() <= 0 and not any(isinstance(g, (int, float)) and g > 0 for g in declared):
        return None  # nothing kept for production: no nvidia-smi call
    procs = gpu_procs()
    if procs is None:
        return None
    kept, kept_why = build_gpu_kept(procs, held)
    want = kept + sum(_gpu_need(w.get("gpu_mem")) for w in waiters)
    if want <= 0:
        return None
    free = gpu_free_gib()
    if free is None or free >= want:
        return None
    use: dict = {}
    for p in procs:
        if p.get("unit"):
            use[p["unit"]] = use.get(p["unit"], 0.0) + p["gib"]
    others = [h for h in held if str(h.get("slot", "")).split(".")[0] == cls and h.get("prio") in PRIOS
              and not is_prod(h.get("prio")) and not (h.get("name") or "").startswith("hold:")
              and use.get(h.get("unit"), 0) > 0]
    first = min(others, key=lambda h: (rank(h), -(h.get("since") or 0)), default=None)
    if first is None or (pid is not None and first.get("pid") != pid):
        return None
    parts = [f"{kept:.1f} GiB kept for production builds ({kept_why})"] if kept else []
    parts += [f"prod job {w.get('who')} ({w.get('name') or w.get('cmd', '')[:60]}) waits for "
              f"{_gpu_need(w.get('gpu_mem')):.1f} GiB" for w in waiters]
    return (f"GPU memory: {free:.1f} GiB free < {want:.1f} GiB needed for production: " + "; ".join(parts)
            + f"; this job uses {use.get(first.get('unit'), 0):.1f} GiB")


def gpu_status() -> list[str]:
    """heavy status lines: the GPU memory of each process, by owner (#897)."""
    procs = gpu_procs()
    if procs is None:
        return []
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total,memory.used,memory.free",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20).stdout
        total, used, free = (float(x) / 1024 for x in out.splitlines()[0].split(","))
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return []
    held = holders()
    kept, why = build_gpu_kept(procs, held)
    lines = [f"gpu memory: {used:.1f} of {total:.1f} GiB used, {free:.1f} GiB free"
             + (f"; kept for production builds: {kept:.1f} GiB ({why})" if kept or why else "")]
    jobs = {h.get("unit"): h for h in held if h.get("unit")}
    ctrs = set(prod_containers())
    owners: dict = {}
    for p in procs:
        if p.get("unit") and p["unit"] in jobs:
            h = jobs[p["unit"]]
            key = f"{p['unit']} [{h.get('prio') or 'normal'}] {h.get('who')}: {h.get('name') or h.get('cmd', '')[:60]}"
        elif p.get("unit"):
            key = f"{p['unit']} (heavy job)"
        elif p.get("container"):
            key = f"container {p['container']}" + (" [production builds]" if p["container"] in ctrs else "")
        else:
            key = f"pid {p['pid']} {p['name']} (outside heavy)"
        owners[key] = owners.get(key, 0.0) + p["gib"]
    for key, gib in sorted(owners.items(), key=lambda kv: -kv[1]):
        lines.append(f"  {gib:5.1f} GiB {key}")
    return lines


# ------------------------------------------------------------- waiting jobs (for heavy status)
def _wait_path(pid: int) -> Path:
    return DIR / "wait" / f"{pid}.json"


def _say_wait(info: dict, cls: str, why: str | None) -> None:
    p = _wait_path(info["pid"])
    try:
        if why is None:
            p.unlink(missing_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({**info, "class": cls, "why": why}))
    except OSError:
        pass


def waiting() -> list[dict]:
    """The jobs that wait now, with why (files of dead heavy processes are removed)."""
    out = []
    for p in sorted((DIR / "wait").glob("*.json")) if (DIR / "wait").exists() else []:
        try:
            w = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if not Path(f"/proc/{w.get('pid')}").exists():
            p.unlink(missing_ok=True)
            continue
        out.append(w)
    return out


# ------------------------------------------------------------- cleanup
STOP_TIMEOUT_S = 60.0  # systemctl --user stop of a job's scope (#1889)
KILL_WAIT_S = 60.0  # after the SIGKILL of a scope that did not stop in time: wait this long until it is inactive
STUCK_RC = 71  # heavy's exit code when the job's scope does not stop (#1889)
_LIVE = ("active", "activating", "deactivating", "reloading", "refreshing")


def _err(msg: str) -> None:
    print(f"heavy: {msg}", file=sys.stderr, flush=True)


def _why(e: BaseException) -> str:
    return f"timed out after {e.timeout:.0f} s" if isinstance(e, subprocess.TimeoutExpired) else str(e) or type(e).__name__


def _scope_state(unit: str) -> str | None:
    """`systemctl --user is-active` of the scope ("inactive" also for an unknown unit); None if systemctl fails."""
    try:
        return subprocess.run(["systemctl", "--user", "is-active", f"{unit}.scope"], capture_output=True, text=True,
                              timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


# ------------------------------------------------------------- CPU next to a big build (#2189)
# placeframe #2183: user.slice and system.slice have the same cpu.weight, so the production reconstructor container
# (system.slice) got about half of the 16 cores while non-prod heavy jobs ran. While a hold whose reason has
# HEAVY_BUILD_CPU_MATCH ("big reconstruction") is active, the scopes of all running non-prod heavy jobs share at most
# HEAVY_BUILD_CPU_CORES cores together: each scope gets CPUQuota = cores / n (n: such jobs now), never more than its
# own --cpus. Each job sets its own scope in its poll loop (every POLL s), so the shares follow when jobs start or
# end, and the job sets its --cpus limit (or none) again when the hold ends. Containers that a job starts run outside
# its scope and are not limited.


def build_cpu_cores() -> float:
    """The joint CPU budget (cores) of non-prod jobs next to a big build; 0: off."""
    return _num("HEAVY_BUILD_CPU_CORES", config.HEAVY_BUILD_CPU_CORES)


def build_cpu_exempt(prio: str | None) -> bool:
    """Jobs of these priorities keep their own CPU limit (prod, user-test)."""
    v = os.environ.get("HEAVY_BUILD_CPU_EXEMPT_PRIOS") or config.HEAVY_BUILD_CPU_EXEMPT_PRIOS
    return str(prio or "normal").lower() in {x.strip().lower() for x in v.split(",") if x.strip()}


def build_cpu_hold(held: list[dict], now: float | None = None) -> dict | None:
    """The active hold whose reason has HEAVY_BUILD_CPU_MATCH (an expired --until does not count); None: none."""
    match = (os.environ.get("HEAVY_BUILD_CPU_MATCH") or config.HEAVY_BUILD_CPU_MATCH).strip().lower()
    now = time.time() if now is None else now
    for h in holds(held):
        if match and match in h["reason"].lower() and not (h.get("until") and float(h["until"]) < now):
            return h
    return None


def build_cpu_quota(held: list[dict], prio: str, cpus: float | None) -> float | None:
    """The cores for the scope of this job now: its share of the joint budget while a big build hold is active, else
    its --cpus. None: no limit."""
    cpus, budget = cpus or None, build_cpu_cores()
    if budget <= 0 or build_cpu_exempt(prio) or build_cpu_hold(held) is None:
        return cpus
    units = {h["unit"] for h in held if h.get("unit") and not (h.get("name") or "").startswith("hold:")
             and not build_cpu_exempt(h.get("prio"))}
    share = budget / max(1, len(units))
    return share if cpus is None else min(cpus, share)


def set_cpu_quota(unit: str, cores: float | None) -> bool:
    """CPUQuota of the job's scope now (--runtime: not kept after the scope ends). None: no limit. True: it was set."""
    value = "" if cores is None else f"{max(1, round(cores * 100))}%"
    try:
        r = subprocess.run(["systemctl", "--user", "set-property", "--runtime", f"{unit}.scope", f"CPUQuota={value}"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        _err(f"systemctl --user set-property {unit}.scope CPUQuota={value}: {_why(e)}")
        return False
    if r.returncode != 0:
        _err(f"systemctl --user set-property {unit}.scope CPUQuota={value}: {r.stderr.strip()[:200]}")
    return r.returncode == 0


def build_cpu_step(unit: str, prio: str, cpus: float | None, now_cores: float | None,
                   held: list[dict] | None = None) -> float | None:
    """One check of the poll loop: set the scope's CPUQuota if its target changed. Returns the cores now set."""
    if build_cpu_exempt(prio):
        return now_cores
    try:
        want = build_cpu_quota(holders() if held is None else held, prio, cpus)
    except OSError:
        return now_cores
    cpus = cpus or None
    if want == now_cores or (want is not None and now_cores is not None and abs(want - now_cores) < 0.01):
        return now_cores
    if not set_cpu_quota(unit, want):
        return now_cores
    if want != cpus:
        print(f"heavy: a big build holds the machine; this job gets at most {want:g} cores (CPUQuota; non-prod "
              f"jobs share {build_cpu_cores():g} cores, HEAVY_BUILD_CPU_CORES, #2189)", file=sys.stderr, flush=True)
    else:
        print(f"heavy: the big build hold ended; this job has its own CPU limit again "
              f"({f'{cpus:g} cores' if cpus else 'none'}, #2189)", file=sys.stderr, flush=True)
    return want


def _kill_unit(unit: str, wait_s: float = KILL_WAIT_S) -> bool:
    """SIGKILL to all processes of the scope, then wait up to wait_s until it is not live (#1889). True: it stopped."""
    try:
        subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", f"{unit}.scope"], capture_output=True,
                       timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        _err(f"systemctl --user kill --signal=SIGKILL {unit}.scope: {_why(e)}")
    end = time.time() + wait_s
    while True:
        state = _scope_state(unit)
        if state is not None and state not in _LIVE:
            return True
        if time.time() >= end:
            return False
        time.sleep(1.0)


def _stop_unit(unit: str) -> bool:
    """Stop the job's scope and its labelled containers. Never raises (#1889: a stop that took over 60 s raised
    TimeoutExpired, and a GPU yield failed the job). A stop that times out or fails gets a SIGKILL of the scope.
    True: the scope stopped; False: it is still live after the SIGKILL and KILL_WAIT_S."""
    ok = True
    try:  # #1906: a paused job (SIGSTOP, CUDA checkpoint) gets SIGCONT first, so it can end on SIGTERM
        from . import heavy_gpu
        heavy_gpu.thaw_if_paused(unit)
    except Exception:  # noqa: BLE001  a stop must not fail on this
        pass
    try:  # work item 2676: a job paused by the pressure governor (cgroup.freeze, SIGSTOP of its containers) is thawed first
        from . import heavy_gov
        heavy_gov.thaw_unit(unit)
    except Exception:  # noqa: BLE001  a stop must not fail on this
        pass
    try:
        subprocess.run(["systemctl", "--user", "stop", f"{unit}.scope"], capture_output=True, timeout=STOP_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        _err(f"systemctl --user stop {unit}.scope: {_why(e)}; sends SIGKILL to the scope (#1889)")
        ok = _kill_unit(unit)
        _err(f"{unit}.scope stopped after the SIGKILL" if ok
             else f"{unit}.scope is still live {KILL_WAIT_S:.0f} s after the SIGKILL")
    if shutil.which("docker"):
        try:
            ids = subprocess.run(["docker", "ps", "-q", "--filter", f"label=heavy.unit={unit}"],
                                 capture_output=True, text=True, timeout=30).stdout.split()
            if ids:
                subprocess.run(["docker", "stop", "-t", "10", *ids], capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as e:
            _err(f"docker stop of the containers labelled heavy.unit={unit}: {_why(e)}")
    return ok


def sweep() -> list[str]:
    """Stop heavy scopes whose heavy process is gone (it was killed hard). Returns the units stopped."""
    stopped = []
    try:
        out = subprocess.run(["systemctl", "--user", "list-units", "--type=scope", "--state=running",
                              "--no-legend", "--plain", "heavy-*"], capture_output=True, text=True,
                             timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return stopped
    for line in out.splitlines():
        unit = line.split()[0].removesuffix(".scope") if line.split() else ""
        if unit.startswith("heavy-") and not _owner_alive(unit) and _stop_unit(unit):
            stopped.append(unit)
    if (DIR / "colab-sessions").exists():  # #1573: Colab runtimes of heavy processes that were killed hard
        from . import heavy_colab
        stopped += heavy_colab.sweep()
    return stopped


def _owner_alive(unit: str) -> bool:
    """Is the heavy process that started this scope still running? Its pid ends the unit's name.

    Only the owner's death makes a scope an orphan: slot files can't tell (another data folder,
    a test, or a scope started before a restart has none here), so they are not used for this.
    """
    pid = unit.rsplit("-", 1)[-1]
    if not pid.isdigit():
        return True  # not a name heavy makes: leave it alone
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False  # gone
    return b"heavy" in cmd  # a pid reused by another program: the owner is gone


# ------------------------------------------------------------- running
_DM_SKIP: set[str] | None = None


def _under_dm() -> set[str]:
    """major:minor of the devices under device-mapper (LVM) volumes, and of their whole disks.

    io.stat lists an LVM volume and the disk partition under it with the same bytes, so summing
    every line counts each byte twice; the volume's line is kept.
    """
    global _DM_SKIP
    if _DM_SKIP is None:
        skip = set()
        for slave in Path("/sys/block").glob("dm-*/slaves/*"):
            for dev in (Path("/sys/class/block") / slave.name, (Path("/sys/class/block") / slave.name).resolve().parent):
                try:
                    skip.add((dev / "dev").read_text().strip())
                except OSError:
                    pass
        _DM_SKIP = skip
    return _DM_SKIP


def _usage(pid: int) -> dict:
    """The job's scope totals so far: peak memory, CPU seconds, bytes read and written."""
    try:
        cg = Path("/sys/fs/cgroup" + Path(f"/proc/{pid}/cgroup").read_text().split(":", 2)[2].strip())
    except (OSError, IndexError):
        return {}
    return _cg_usage(cg)


def _cg_usage(cg: Path) -> dict:
    """A cgroup's totals: peak memory, CPU seconds, bytes read and written."""
    out: dict = {}
    if not cg.is_dir():
        return out
    try:
        out["peak"] = int((cg / "memory.peak").read_text())  # includes the file cache it caused
    except (OSError, ValueError):
        pass
    try:  # the job's own memory (anonymous pages), without the file cache; its max over the samples
        stat = dict(line.split() for line in (cg / "memory.stat").read_text().splitlines())
        out["anon"] = int(stat.get("anon", 0))
    except (OSError, ValueError):
        pass
    try:
        cpu = dict(line.split() for line in (cg / "cpu.stat").read_text().splitlines())
        out["cpu_s"] = round(int(cpu.get("usage_usec", 0)) / 1e6, 1)
    except (OSError, ValueError):
        pass
    try:
        rd = wr = 0
        skip = _under_dm()
        for line in (cg / "io.stat").read_text().splitlines():
            if not line.split() or line.split()[0] in skip:
                continue  # the disk under an LVM volume: the volume's line has the same bytes
            fields = dict(f.split("=") for f in line.split()[1:] if "=" in f)
            rd += int(fields.get("rbytes", 0))
            wr += int(fields.get("wbytes", 0))
        out["read"], out["written"] = rd, wr
    except (OSError, ValueError):
        pass
    return out


INPUT_MAX = 20
DIR_MAX_FILES = 10000


def _input(path: str) -> dict | None:
    """A cheap content record of an input file or directory (None: not an existing path)."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    p = os.path.abspath(path)
    if os.path.isdir(p):
        files = size = 0
        for root, _dirs, names in os.walk(p):
            for n in names:
                try:
                    size += os.stat(os.path.join(root, n)).st_size
                except OSError:
                    continue
                files += 1
                if files >= DIR_MAX_FILES:
                    return {"path": p, "files": files, "bytes": size, "partial": True}
        return {"path": p, "files": files, "bytes": size}
    if not os.path.isfile(p):
        return None
    h = hashlib.sha1(str(st.st_size).encode())
    try:
        with open(p, "rb") as f:
            h.update(f.read(1 << 20))
    except OSError:
        return {"path": p, "bytes": st.st_size, "mtime": int(st.st_mtime)}
    return {"path": p, "bytes": st.st_size, "mtime": int(st.st_mtime), "id": h.hexdigest()[:16]}


def inputs(cmd: list[str], given: list[str]) -> list[dict]:
    """--input paths (files or dirs), then the command's arguments that are existing files."""
    out, seen = [], set()
    for path in given:
        rec = _input(path)
        if rec and rec["path"] not in seen:
            seen.add(rec["path"])
            out.append(rec)
    for arg in cmd[1:]:
        if len(out) >= INPUT_MAX:
            break
        for a in (arg, arg.partition("=")[2]):  # --in=/x/y.insv
            if not a or a.startswith("-") or "/" not in a and "." not in a:
                continue
            try:
                if not os.path.isfile(a):
                    continue
            except (OSError, ValueError):
                continue
            rec = _input(a)
            if rec and rec["path"] not in seen:
                seen.add(rec["path"])
                out.append(rec)
    return out


def _ctr_usage(unit: str, known: dict) -> None:
    """Fold the cgroup totals of the job's labelled containers into known[id] (kept after they exit)."""
    if not shutil.which("docker"):
        return
    try:
        ids = subprocess.run(["docker", "ps", "-q", "--no-trunc", "--filter", f"label=heavy.unit={unit}"],
                             capture_output=True, text=True, timeout=10).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return
    for cid in ids:
        now = _cg_usage(Path(f"/sys/fs/cgroup/system.slice/docker-{cid}.scope"))
        if now:
            known[cid] = {k: max(v, known.get(cid, {}).get(k, 0)) for k, v in now.items()}


def _log(rec: dict) -> None:
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


GRADLE_NAMES = {"gradle", "gradlew", "gradlew.bat"}
KOTLIN_STRATEGY = "kotlin.compiler.execution.strategy"
DAEMON_FLAGS = ("--daemon", "--no-daemon")


def _is_gradle(word: str) -> bool:
    return os.path.basename(word) in GRADLE_NAMES


def _gradle_flags(args: list[str], env: dict) -> list[str]:
    """The flags to add to a gradle command line with these arguments, if the user chose nothing."""
    opts = " ".join(env.get(k, "") for k in ("GRADLE_OPTS", "JAVA_OPTS"))
    props = " ".join(k for k in env if k.startswith("ORG_GRADLE_PROJECT_"))
    add = []
    if not any(a in DAEMON_FLAGS or a.startswith("-Dorg.gradle.daemon") for a in args) \
            and "org.gradle.daemon" not in opts:
        add.append("--no-daemon")
    if not any(KOTLIN_STRATEGY in a for a in args) and KOTLIN_STRATEGY not in opts + " " + props:
        add.append(f"-P{KOTLIN_STRATEGY}=in-process")
    return add


def gradle_cmd(cmd: list[str], env: dict) -> list[str]:
    """Make a Gradle command run its build and the Kotlin compiler in the job's own processes.

    Gradle normally gives the build to a daemon that stays for 3 h, and the Kotlin plugin compiles in a
    Kotlin daemon. If one is already running (started outside heavy), the work and its memory go to that
    process, outside this job's scope and limit. --no-daemon makes Gradle run the build in this command
    (or in a single-use child that ends with the build). kotlin.compiler.execution.strategy is a Gradle
    property of the Kotlin Gradle plugin (not a JVM system property), so it is given with -P; with
    "in-process" the compiler runs in the Gradle build process. A choice already in the arguments or in
    GRADLE_OPTS / JAVA_OPTS / ORG_GRADLE_PROJECT_* is kept. "sh -c" / "bash -c" with one simple
    gradle command (no shell operators) gets the same flags; other commands are unchanged.
    """
    if not cmd:
        return cmd
    if _is_gradle(cmd[0]):
        return [*cmd, *_gradle_flags(cmd[1:], env)]
    if os.path.basename(cmd[0]) in ("sh", "bash") and len(cmd) >= 3 and cmd[1] == "-c":
        script = cmd[2]
        if re.search(r"[;&|<>`$()\n]", script):
            return cmd
        try:
            words = shlex.split(script)
        except ValueError:
            return cmd
        if words and _is_gradle(words[0]):
            add = _gradle_flags(words[1:], env)
            if add:
                return [cmd[0], cmd[1], script.rstrip() + " " + " ".join(add), *cmd[3:]]
    return cmd


def _unit_gone(unit: str, timeout: float = 30.0) -> None:
    """Wait until systemd has unloaded a scope (a re-run after a yield uses the same unit name)."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            state = subprocess.run(["systemctl", "--user", "show", "-p", "LoadState", "--value", f"{unit}.scope"],
                                   capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return
        if state in ("", "not-found"):
            return
        time.sleep(0.5)


def wait_reason(why: str, blocked: str | None) -> str:
    """The reason class of a wait (#1181): health, hold, ram, paging, prio, gpu-mem, slot, disk (work item 2535),
    pressure (work item 2676: the node is over its pressure profile)."""
    if blocked in ("gpu-mem", "slot", "disk", "pressure"):
        return blocked
    if why.startswith("system health"):
        return "health"
    if why.startswith("RAM (fit") and "HEAVY_RAM_SWAP_MAX_PCT" not in why:  # #2672: its room text names swap
        return "ram"
    if "job waits for the" in why and "class first" in why:
        return "prio"
    if "swap" in why or "pages" in why:
        return "paging"
    if "holds the machine" in why:
        return "hold"
    return "ram"


def _wait_slot(cls: str, info: dict, mem: str, max_wait: float, force: bool, prio: str,
               gpu_mem: float | None, waits: dict | None = None, steady_s: float = 0.0,
               disk: str | None = None) -> "Slot | None":
    """Wait for the gate, the room, a higher-priority waiter, the disk budget, GPU memory and a slot; None after max_wait.
    disk (work item 2535): the job's disk; its share is info["io_mb"] (heavy_io.room).
    waits (#1181): {"waits": {reason: s}, "waits_gpu_idle": {reason: s}} is added to while the job waits.
    steady_s (#1842, a rerun after a yield): a job of a GPU class waits until its GPU memory fits this long."""
    started_wait, said, slot_since, last, fits_since = time.time(), "", None, None, None
    gpu_wait_s, gpu_seen = 0.0, None  # #2757: the time that this job waited for GPU memory, and its last check then
    sched_on = _gpu_mode() == "on" and cls in GPU_CLASSES
    utils: list[tuple[float, float]] = []
    seen_since: float | None = None
    paging_since: float | None = None  # #1975: when paging first stopped this job
    paging_said = False
    ram_late: list = [None]
    disk_late: list = [None]
    if disk:
        from . import heavy_io
        disk_busy = heavy_io.Busy()

    def disk_room():  # work item 2535: the disk budget; the pressure rule ends after HEAVY_DISK_PRESSURE_WAIT_MAX_S
        ok = force or time.time() - started_wait >= heavy_io.pressure_wait_max_s()
        return heavy_io.room(disk, info["io_mb"], info, disk_busy, pressure_ok=ok)[0]

    def take_ram(fn):  # #2102: in mode on the measured RAM rule is checked again under one lock with the slot take
        ram_late[0] = None
        if not ram_admits():  # #2141: in mode on (and fit, #2672) the measured rule checks every job
            return fn()
        with ram_admit_lock():
            ram_late[0] = room(cls, mem, kind=info.get("kind"), prio=prio, info=info, paging=False)
            return None if ram_late[0] else fn()

    def take(fn):  # work item 2535: the disk budget is checked again under the disk lock with the slot take
        disk_late[0] = None
        if not disk:
            return take_ram(fn)
        with heavy_io.lock(disk):
            disk_late[0] = disk_room()
            return None if disk_late[0] else take_ram(fn)

    while True:
        blocked = None
        why = None if force else gate()
        if why is None and not force and info.get("ram_requeued"):  # #2784: no stop and start in turns
            from . import heavy_ram
            why = heavy_ram.wait_why(info)
        if why is None:
            paging_s = time.time() - paging_since if paging_since else 0.0
            why = room(cls, mem, kind=info.get("kind"), prio=prio, paging_s=paging_s, info=info)  # checked before the slot, so a waiting job does not keep a slot
            if why and why.startswith(RAM_NEVER):  # #2672: no wait; the job fails at once
                _say_wait(info, cls, None)
                _count_wait(waits, last)
                raise RamNeverFits(why)
            if why and wait_reason(why, None) == "paging":
                paging_since = paging_since or time.time()
            elif paging_since and not paging_said and paging_s >= swap_wait_max_s() > 0:
                print(f"heavy: this job has waited {paging_s / 60:.0f} min since paging first stopped it "
                      f"(HEAVY_SWAP_WAIT_MAX_S): paging no longer stops it (#1975)", file=sys.stderr, flush=True)
                paging_said = True
        if why is None:
            why = ahead(cls, prio, info["pid"])
        if why is None and not force:  # work item 2676: no new non-prod job while the node is over its profile
            try:
                from . import heavy_gov
                why = heavy_gov.admit(info)
            except Exception as e:  # noqa: BLE001  the governor must not stop the admission
                print(f"heavy: pressure governor: {_why(e)}", file=sys.stderr, flush=True)
                why = None
            blocked = "pressure" if why else None
        if why is None and disk:
            why = disk_room()
            blocked = "disk" if why else None
        if why is None and sched_on:  # #1906: admission by measured GPU memory, one admission at a time
            from . import heavy_gpu
            with heavy_gpu.admit_lock():
                ok, why, scen = heavy_gpu.admit(cls, info, "slot")
                if scen == 5:
                    _say_wait(info, cls, None)
                    _count_wait(waits, last)
                    raise NeverFits(why)
                if ok and steady_s > 0:
                    fits_since = fits_since or time.time()
                    if time.time() - fits_since < steady_s:
                        ok, why = False, (f"GPU memory fits; a rerun after a yield waits until it fits for "
                                          f"{steady_s:.0f} s (#1842); {time.time() - fits_since:.0f} s so far")
                elif not ok:
                    fits_since = None
                if ok:
                    def take_any():  # info as it is after disk_room (#3007: "io_loan")
                        run_info = {**info, "run_since": time.time()}
                        return take_slot(cls, run_info) or heavy_gpu.take_extra_slot(cls, run_info)
                    slot = take(take_any)
                    if slot is not None:
                        print(f"heavy: GPU memory fits ({why}): the job starts (#1906)", file=sys.stderr, flush=True)
                        _say_wait(info, cls, None)
                        _count_wait(waits, last)
                        return slot
                    why = disk_late[0] or ram_late[0] or heavy_gpu.extra_slot_blocked(cls, info) or \
                        f"GPU memory fits, but all {cls} slots are in use (HEAVY_GPU_MAX_JOBS)"
            blocked = "disk" if disk_late[0] else None if ram_late[0] else \
                "gpu-mem" if why and not why.startswith("GPU memory fits, but") else "slot"
        elif why is None:
            why = gpu_room(cls, gpu_mem, prio)
            blocked = "gpu-mem" if why else None
            if steady_s > 0 and cls in GPU_CLASSES:
                fits_since = None if why else (fits_since or time.time())
                if why is None and time.time() - fits_since < steady_s:
                    why = (f"GPU memory fits; a rerun after a yield waits until it fits for {steady_s:.0f} s "
                           f"(#1842); {time.time() - fits_since:.0f} s so far")
                    blocked = "gpu-mem"
        on = fix_1181()
        util = gpu_util() if on and cls in GPU_CLASSES else None
        now = time.time()
        if util is None:
            utils, seen_since = [], None
        else:
            seen_since = seen_since or now
            utils = [s for s in utils if now - s[0] <= gpu_idle_s()] + [(now, util)]
        if why is None:
            slot, idle_note = take(lambda: take_slot(cls, {**info, "run_since": time.time()})), ""
            if slot is None and on and cls in GPU_CLASSES and gpu_idle_slots() > 0 and seen_since is not None \
                    and gpu_quiet(utils, seen_since, now):
                pending, pending_why = gpu_pending_gib() if gpu_idle_mean_pct() is not None else (0.0, "")
                if pending > 0 and gpu_room(cls, gpu_mem, prio, extra=pending) is not None:
                    idle_note = (f"; the GPU is idle, but an idle-GPU slot also waits for the GPU memory that running "
                                 f"jobs declared and do not use yet ({pending_why})")
                elif not ram_late[0] and not disk_late[0]:
                    slot = take(lambda: take_idle_slot(cls, info))
                if slot is not None:
                    mean = sum(u for _, u in utils) / len(utils)
                    print(f"heavy: the GPU is idle (mean {mean:.0f} % over {now - utils[0][0]:.0f} s): this job "
                          f"takes an idle-GPU slot of {cls} (#1181, #1872)", file=sys.stderr, flush=True)
            if slot is not None:
                _say_wait(info, cls, None)
                _count_wait(waits, last)
                return slot
            busy = ", ".join(f"{h.get('who')} ({h.get('name') or h.get('cmd', '')[:60]})"
                             for h in holders(cls)) or "?"
            why = f"all {slots().get(cls, slots()['default'])} {cls} slots are in use: {busy}{idle_note}"
            blocked = "slot"
            if ram_late[0]:  # the measured RAM rule said no under the lock (another job started meanwhile)
                why, blocked = ram_late[0], None
            if disk_late[0]:  # the disk budget said no under the disk lock (another disk job started meanwhile)
                why, blocked = disk_late[0], "disk"
        if on:
            _count_wait(waits, last)
            last = (time.time(), wait_reason(why, blocked), util)
        if why.split(";")[0] != said.split(";")[0]:  # not again for each change of the free memory
            print(f"heavy: waiting: {why}", file=sys.stderr, flush=True)
        said = why
        slot_since = (slot_since or time.time()) if blocked == "slot" else None  # yield_to counts only slot waits
        if gpu_seen is not None:
            gpu_wait_s += time.time() - gpu_seen
        gpu_seen = time.time() if blocked == "gpu-mem" else None
        _say_wait({**info, "blocked": blocked, "waits_since": slot_since, "reason": wait_reason(why, blocked),
                   **({"gpu_wait_s": round(gpu_wait_s, 1)} if gpu_wait_s else {})}, cls, why)
        if time.time() - started_wait > max_wait:
            _say_wait(info, cls, None)
            _count_wait(waits, last)
            if waits is not None:  # the give-up file (HEAVY_GIVEUP_FILE) names the last wait
                waits["last_why"], waits["last_reason"] = why, wait_reason(why, blocked)
            return None
        try:
            _wait_tick(cls, wait_poll_s(prio, time.time() - started_wait),
                       max(0.0, max_wait - (time.time() - started_wait)) + 0.01)
        except KeyboardInterrupt:
            _say_wait(info, cls, None)
            raise


# placeframe #2488: the poll interval of a waiting job. A job checks every POLL s in its first WAIT_SLOW_AFTER_S of
# waiting, then every WAIT_POLL_SLOW_X * POLL s. A prod job always checks every POLL s. Between the checks the job
# looks at the mtime of the wake file of its class (DIR/wake/<class>) every WAKE_STEP_S: a released slot of the class
# touches the file, so a waiter checks again at once (a stat costs almost no CPU). Slot order and priorities do not change: ahead() decides.
WAIT_SLOW_AFTER_S = 120.0
WAIT_POLL_SLOW_X = 3.0
WAKE_STEP_S = 1.0


def wait_poll_s(prio: str, waited: float) -> float:
    """The interval between two checks of a waiting job (#2488)."""
    if prio == "prod" or waited < WAIT_SLOW_AFTER_S:
        return POLL
    return POLL * WAIT_POLL_SLOW_X


def _wake_path(cls: str) -> Path:
    return DIR / "wake" / cls


def _wake_stamp(cls: str) -> int | None:
    try:
        return _wake_path(cls).stat().st_mtime_ns
    except OSError:
        return None


def wake_waiters(cls: str) -> None:
    """Tell the waiting jobs of a class to check again now (#2488): touch DIR/wake/<class>."""
    try:
        p = _wake_path(cls)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
    except OSError:
        pass


def _wait_tick(cls: str, interval: float, left: float) -> None:
    """Sleep up to interval s (and not past left s), but stop early when the wake file of cls changes (#2488).
    It sleeps in steps of WAKE_STEP_S (at most POLL), a fixed number of steps: a test's fake sleep ends it too."""
    total = max(0.0, min(interval, left))
    step = min(WAKE_STEP_S, POLL) or total
    stamp = _wake_stamp(cls)
    while total > 1e-9:
        d = min(step, total)
        time.sleep(d)
        total -= d
        if _wake_stamp(cls) != stamp:
            return


class NeverFits(Exception):
    """#1906 (5): the job's GPU memory need is more than the GPU has without the reserve: it is never queued."""


class RamNeverFits(NeverFits):
    """#2672: the job's expected RAM peak is more than MemTotal - HEAVY_RAM_RESERVE_GIB: it is never queued."""


NOFIT_RC = 76  # heavy's exit code for a job that can never fit on the GPU (#1906) or in RAM (#2672)
GAVE_UP_RC = 75  # heavy's exit code when it waited longer than --max-wait
GIVEUP_ENV = "HEAVY_GIVEUP_FILE"  # placeframe #2455: the caller's path of the give-up file


def write_giveup(cls: str, name: str, cmd: list[str], max_wait: float, waited: float,
                 waits: dict | None) -> None:
    """When $HEAVY_GIVEUP_FILE is set: write a JSON file there that says why heavy gave up (exit 75), so that the
    caller reads it and does not search heavy's words in a log. Fields: rc, why (the text of the last
    "heavy: waiting:" line), reason (wait_reason class), class, name, cmd, max_wait_s, waited_s, pid, at.
    The write is atomic (a temporary file, then a rename). An error does not change heavy's exit code."""
    path = os.environ.get(GIVEUP_ENV, "").strip()
    if not path:
        return
    w = waits or {}
    body = {"rc": GAVE_UP_RC, "why": w.get("last_why"), "reason": w.get("last_reason"), "class": cls,
            "name": name, "cmd": " ".join(cmd)[:300], "max_wait_s": round(max_wait, 1),
            "waited_s": round(waited, 1), "pid": os.getpid(), "at": time.time()}
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(body) + "\n")
        os.replace(tmp, p)
    except OSError as e:
        print(f"heavy: could not write the give-up file {path}: {e}", file=sys.stderr)


def _count_wait(waits: dict | None, last: tuple | None) -> None:
    """Add the time since the last check to its reason (and, when the GPU was idle then, to waits_gpu_idle)."""
    if waits is None or last is None:
        return
    t, reason, util = last
    dt = max(0.0, time.time() - t)
    w = waits.setdefault("waits", {})
    w[reason] = w.get(reason, 0.0) + dt
    if util is not None and util <= GPU_IDLE_PCT:
        g = waits.setdefault("waits_gpu_idle", {})
        g[reason] = g.get(reason, 0.0) + dt


def run(cls: str, cmd: list[str], mem: str, swap: str, cpus: float | None, max_wait: float,
        force: bool, name: str = "", given_inputs: list[str] | None = None, prio: str | None = None,
        gpu_mem: float | None = None, kind: str | None = None, pass_kinds: str = "", pass_prio: str = "",
        block_prio: str = "", pausable: bool = False, preempt: str | None = None, until: float | None = None,
        block_classes: str = "", resumable: bool = False, disk: str | None = None, io_mb: float | None = None,
        protect_compute: bool = False) -> int:
    cls = _cls(cls)
    from . import heavy_gpu, heavy_gov, heavy_io, heavy_ram
    disk_none = disk is not None and disk.strip().lower() in ("", "none")  # work item 2676: declares no disk IO
    disk = heavy_io.job_disk(cls, disk)  # work item 2535: --disk, else the default disk of the class
    if heavy_io.mode() == "off":
        disk = None
    share = heavy_io.share(disk, io_mb) if disk else None
    pausable = pausable or os.environ.get("HEAVY_PAUSABLE", "") == "1"
    resumable = resumable or os.environ.get("HEAVY_RESUMABLE", "") == "1"
    kind = kind or os.environ.get("HEAVY_KIND") or None
    lists = {k: [x.strip() for x in v.split(",") if x.strip()]
             for k, v in (("pass_kinds", pass_kinds), ("pass_prio", pass_prio), ("block_prio", block_prio),
                          ("block_classes", block_classes))}
    prio = prio_name(prio)
    who = os.environ.get("WORKLOG_WORKER") or os.environ.get("USER", "?")
    unit = f"heavy-{cls}-{os.getpid()}"
    rerun = (["heavy", "--class", cls, "--mem", mem] + (["--swap", swap] if swap != config.HEAVY_SWAP else [])
             + (["--cpus", f"{cpus:g}"] if cpus else []) + (["--name", name] if name else [])
             + (["--prio", prio] if prio != "normal" else []) + (["--gpu-mem", f"{gpu_mem:g}"] if gpu_mem is not None else [])
             + (["--kind", kind] if kind else []) + (["--pausable"] if pausable else [])
             + (["--resumable"] if resumable else []) + (["--protect-compute"] if protect_compute else [])
             + (["--preempt", preempt] if preempt else [])
             + (["--disk", disk] if disk else []) + (["--io-mb", f"{io_mb:g}"] if disk and io_mb else [])
             + [x for k, v in lists.items() if v for x in (f"--{k.replace('_', '-')}", ",".join(v))]
             + ["--", *cmd])
    info = {"pid": os.getpid(), "unit": unit, "who": who, "name": name, "cmd": " ".join(cmd)[:300],
            "mem": mem, "prio": prio, "since": time.time(), "cwd": os.getcwd(), "rerun": shlex.join(rerun),
            **({"gpu_mem": gpu_mem} if gpu_mem is not None else {}), **({"kind": kind} if kind else {}),
            **({"first": True} if first_env() else {}),  # placeframe work item 2515: phone uploads first
            **{k: v for k, v in lists.items() if v},
            # #1906: the job's signature (learned peaks), pause and requeue flags, the hold's end
            "sig": heavy_gpu.signature(cls, name, " ".join(cmd)), **({"pausable": True} if pausable else {}),
            **({"preempt": preempt} if preempt else {}), **({"until": until} if until is not None else {}),
            **({"resumable": True} if resumable else {}),  # #2357: a prod GPU job that waits may stop it
            **({"protect_compute": True} if protect_compute else {}),  # #2807: its GPU bursts stop lower GPU jobs
            **({"disk": disk, "io_mb": share} if disk else {}),  # work item 2535: the job's disk and budget share
            **({"disk_none": True} if disk_none else {}),
            "gov": True}  # work item 2676: this heavy pauses itself for the pressure profile (heavy_gov)
    if name.startswith("hold:") and until is None and _gpu_mode() == "on":
        info["until"] = info["since"] + heavy_gpu.hold_default_s()
        print(f"heavy: a hold needs an end (--until); this one ends in {heavy_gpu.hold_default_s() / 3600:g} h "
              f"(HEAVY_HOLD_DEFAULT_H, #1906)", file=sys.stderr, flush=True)
    if cls in GPU_CLASSES:
        heavy_gpu.start_monitor()
    sweep()
    props = ["-p", f"MemoryMax={mem}", "-p", f"MemorySwapMax={swap}"]
    if cpus:
        props += ["-p", f"CPUQuota={int(cpus * 100)}%"]
    env = {**os.environ, "HEAVY_UNIT": unit, "HEAVY_CLASS": cls}
    if disk:  # work item 2535: containers run outside the scope; `docker run $HEAVY_DOCKER_IO` limits their IO
        env.update(HEAVY_DISK=disk, HEAVY_IO_MB=f"{share:g}", HEAVY_DOCKER_IO=heavy_io.docker_flags(disk, share))

    def pdeathsig():  # the job gets SIGTERM if heavy dies
        try:
            import ctypes
            ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
        except OSError:
            pass

    thr: list = [None]  # work item 2535: the disk throttle of the current run
    ram_give = heavy_ram.eligible(info)  # work item 2784: this job may stop itself when the RAM is low
    gov: list = [None]  # work item 2676: the pressure governor of the current run

    def stop(signum, frame):
        if gov[0]:
            gov[0].thaw()
        if thr[0]:
            thr[0].thaw()  # a frozen scope gets the SIGTERM of the stop only after a thaw
        _stop_unit(unit)

    rc, use, ctrs = 1, {}, {}
    uma = UnifiedPeak()  # #2736: the RAM peak with the GPU memory, over all runs of this job
    ins = inputs(cmd, given_inputs or [])
    cmd = gradle_cmd(cmd, env)
    t_start, waited, yields, waits = time.time(), 0.0, 0, {}
    level = 0  # #1842: yields since the job last ran HEAVY_YIELD_RESET_S without a yield (the back-off step)
    while True:
        w0 = time.time()
        if level:
            _backoff_wait(cls, info, level, waits)
        try:
            slot = _wait_slot(cls, info, mem, max_wait, force, prio, gpu_mem, waits,  # each wait (also after a yield): max_wait
                              steady_s=yield_steady_s() if level else 0.0, disk=disk)
        except RamNeverFits as e:
            print(f"heavy: {e} (exit {NOFIT_RC})", file=sys.stderr, flush=True)
            return NOFIT_RC
        except NeverFits as e:
            print(f"heavy: this job can never fit on this GPU: {e}. Use a bigger GPU (Colab/Vast) or a smaller "
                  f"--gpu-mem (#1906)", file=sys.stderr, flush=True)
            return NOFIT_RC
        waited += time.time() - w0
        for k in ("queue_since", "gov_requeued", "ram_requeued"):  # #2757, #2784: only for the wait after such a stop
            info.pop(k, None)
        if slot is None:
            print(f"heavy: gave up after waiting {max_wait / 60:.0f} min", file=sys.stderr)
            write_giveup(cls, name, cmd, max_wait, time.time() - t_start, waits)
            return GAVE_UP_RC
        if yields:
            _unit_gone(unit)  # the scope of the run before must be unloaded, else systemd-run refuses the name
        proc = subprocess.Popen(["systemd-run", "--user", "--scope", "--quiet", "--collect", "--unit", unit,
                                 *no_expand(), *props, "--", *cmd], env=env, preexec_fn=pdeathsig)
        old_handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        yielded, t_run = None, time.time()
        ram_mark, frozen = None, False  # #2784
        cores = cpus or None  # #2189: the CPUQuota of the scope now (None: no limit)
        thr[0] = heavy_io.Throttle(unit, disk, share, prio, hold=name.startswith("hold:"),
                                   loan=bool(info.get("io_loan"))) if disk else None
        gov[0] = None if name.startswith("hold:") or heavy_gov.exempt(info) else heavy_gov.Gov(unit, info, thr[0])
        try:
            t0 = time.monotonic()
            while True:
                try:
                    # Every second in the first 10 s (most decodes are that short), then every POLL seconds.
                    t = 1.0 if time.monotonic() - t0 < 10 else POLL
                    paused = gov[0] is not None and gov[0].paused  # work item 2676: no duty cycles while paused
                    rc = thr[0].wait(proc, t) if thr[0] and not paused else proc.wait(timeout=t)
                    break
                except subprocess.TimeoutExpired:
                    now = _usage(proc.pid)  # the scope is gone once the job ends: keep the last sample
                    use = {k: max(v, use.get(k, 0)) for k, v in now.items()} or use
                    _ctr_usage(unit, ctrs)
                    uma.sample(unit, now.get("anon", 0), ctrs)  # #2736
                    if thr[0]:  # work item 2535: the job's IO rate and its frozen fraction, also for heavy status
                        slot.update(thr[0].step(proc.pid, ctrs, paused))
                    if not name.startswith("hold:"):  # #2189: never a hold's own scope
                        cores = build_cpu_step(unit, prio, cpus, cores)
                    if gov[0]:  # work item 2676: pause or resume this job for the node's pressure profile
                        try:
                            gov[0].step(proc.pid, slot, ctrs)
                            gov[0].yield_step(slot)  # work item 2996: a low job yields its disk
                        except Exception as e:  # noqa: BLE001  the governor must not fail the job
                            print(f"heavy: pressure governor: {_why(e)}", file=sys.stderr, flush=True)
                    ram_mark = heavy_ram.poll(info, slot, proc, ctrs) if ram_give else None
                    if ram_mark:
                        frozen = gov[0] is not None and gov[0].paused and not gov[0].yielding
                        break
                    w = yield_to(cls, prio, info["pid"])
                    if w:
                        yielded = (f"yielding the {cls} slot to the prod job {w.get('who')} "
                                   f"({w.get('name') or w.get('cmd', '')[:60]})")
                    else:
                        why = gpu_yield(cls, prio, info["pid"])  # #897: GPU memory for production builds
                        yielded = f"yielding GPU memory: {why}" if why else None
                    if yielded and proc.poll() is not None:  # it ended meanwhile: keep its exit code, no re-run
                        rc, yielded = proc.poll(), None
                        break
                    if yielded:
                        print(f"heavy: {yielded}; this job is stopped and runs again later", file=sys.stderr,
                              flush=True)
                        break
        finally:
            ran_s = time.time() - t_run
            if gov[0]:
                gov[0].thaw()
            if thr[0]:
                thr[0].thaw()
            if proc.poll() is None:
                stuck = not _stop_unit(unit)
                rc = _reap(proc, unit)
                stuck = stuck or rc is None
            else:
                rc = proc.poll()
                stuck = not _stop_unit(unit)  # what the job left running in its scope or in labelled containers
            slot.release()
            for sig, h in old_handlers.items():  # a signal while it waits again stops heavy, as before the run
                signal.signal(sig, h)
        mark = heavy_gpu.take_requeue_mark(info["pid"]) if cls in GPU_CLASSES else None
        mark = ram_mark or mark
        preempted = False
        if mark and not yielded and rc not in (0, None) and not _stop_mark(info["pid"]).exists():  # #1906: the GPU scheduler requeued it
            yielded = (f"requeued by the {'RAM rule' if ram_mark else 'GPU scheduler'} (scenario "
                       f"{mark.get('scenario')}): {mark.get('why')}")
            preempted = mark.get("scenario") in heavy_gpu.PREEMPTS
            if preempted:  # #2357: a resumable job stopped for a prod GPU job goes back into the queue at once
                info["preempts"] = int(info.get("preempts") or 0) + 1
                info["preempt_why"] = mark.get("why")
                if mark.get("scenario") == heavy_gpu.PAUSED_PREEMPT:  # #2757: behind the waiter, and only on a calm node
                    info.update(queue_since=time.time(), gov_requeued=True,
                                paused_stops=int(info.get("paused_stops") or 0) + 1)
                if ram_mark:  # #2784: a job that the pressure governor had paused also waits for a calm node
                    heavy_ram.requeued(info, ram_mark)
                    if frozen:
                        info["gov_requeued"] = True
                print(f"heavy: {yielded}; this job resumes when there is room (no back-off)", file=sys.stderr,
                      flush=True)
            else:
                print(f"heavy: {yielded}; this job runs again later", file=sys.stderr, flush=True)
                info["requeues"] = int(info.get("requeues") or 0) + 1
        if stuck and (yielded or rc is None):  # #1889: no rerun while the old run still lives
            _err(f"{unit}.scope did not stop (systemctl stop timed out or failed, then SIGKILL); "
                 + ("the job does not run again; " if yielded else "")
                 + f"exit {STUCK_RC}. Check `systemctl --user status {unit}.scope`")
            rc, yielded = None, None
        elif stuck:
            _err(f"{unit}.scope still has processes after the job ended (#1889); keeps the job's exit code {rc}")
        if not yielded:
            break
        yields += 1
        level = 0 if preempted else 1 if time.time() - t_run >= yield_reset_s() else level + 1
    gpu_peak = heavy_gpu.live_peak(unit) if cls in GPU_CLASSES else 0.0
    # #2102: ram_all is the anon peak of the scope plus that of its labelled containers (they run outside the scope)
    ram_all = use.get("anon", 0) + sum(c.get("anon", 0) for c in ctrs.values())
    # #2221: a job measured below 1 MiB, or one that ended before its first sample (< 1 s; no usage), learns 1 MiB.
    # Without it the placeframe "test 1879" probes (sh -c 'exit 3', --mem 1G) never had a history and waited for
    # 1 GiB: 160 of 470 false waits in the #2115 shadow day.
    measured = "anon" in use or (not use and rc is not None and ran_s < 2 and not ctrs)
    ram_all_mib = max(1, ram_all // 1048576) if measured else ram_all // 1048576 or None
    ram_uma_mib = uma.mib(not use and rc is not None and ran_s < 2 and not ctrs)  # #2736
    if gpu_peak or ram_all_mib or ram_uma_mib:
        try:
            heavy_gpu.learn(info["sig"], gpu_gib=gpu_peak or None, ram_mib=use.get("anon", 0) // 1048576 or None,
                            ram_all_mib=ram_all_mib, ram_uma_mib=ram_uma_mib)
            coarse = heavy_gpu.coarse_signature(cls, info.get("cmd") or "")
            if (ram_all_mib or ram_uma_mib) and coarse:  # #2141: the RAM history of the script, for its other argument variants
                heavy_gpu.learn(coarse, ram_all_mib=ram_all_mib, ram_uma_mib=ram_uma_mib)
        except OSError:
            pass
    stopped = _take_stop_mark(info["pid"])
    if stopped:
        print(f"heavy: stopped by `heavy stop` ({stopped.get('by')}"
              + (f": {stopped['why']}" if stopped.get("why") else "") + "); rerun it when the machine is free",
              file=sys.stderr, flush=True)
    _log({**info, "class": cls, **({"stopped": stopped} if stopped else {}), **({"stuck": True} if rc is None else {}), "end": time.time(), "wall_s": round(time.time() - t_start - waited),
          "waited_s": round(waited), "rc": rc, "mem": mem, "peak_mib": use.get("peak", 0) // 1048576,
          "anon_peak_mib": use.get("anon", 0) // 1048576,
          **({"ram_uma_peak_mib": ram_uma_mib} if ram_uma_mib else {}),
          "cpu_s": use.get("cpu_s"), "read_mib": use.get("read", 0) // 1048576,
          "written_mib": use.get("written", 0) // 1048576, "inputs": ins,
          **({"yielded": yields} if yields else {}), **({"gpu_peak_gib": gpu_peak} if gpu_peak else {}),
          **({"requeues": info["requeues"]} if info.get("requeues") else {}),
          **({"preempts": info["preempts"]} if info.get("preempts") else {}),
          **{k: {r: round(v) for r, v in d.items() if round(v)} for k, d in waits.items() if any(round(v) for v in d.values())},
          **({"ctr_cpu_s": round(sum(c.get("cpu_s", 0) for c in ctrs.values()), 1),
              "ctr_peak_mib": max(c.get("peak", 0) for c in ctrs.values()) // 1048576,
              "ctr_read_mib": sum(c.get("read", 0) for c in ctrs.values()) // 1048576,
              "ctr_written_mib": sum(c.get("written", 0) for c in ctrs.values()) // 1048576,
              "containers": len(ctrs)} if ctrs else {})})
    return STUCK_RC if rc is None else exit_code(rc)


def _reap(proc, unit: str) -> int | None:
    """The job's returncode once its process ends after the stop of its scope; None if it does not end (#1889).
    A process that lives on after the scope stop gets a SIGKILL of its own."""
    try:
        return proc.wait(timeout=KILL_WAIT_S)
    except subprocess.TimeoutExpired:
        pass
    _err(f"the job's process {proc.pid} still runs after the stop of {unit}.scope; sends it SIGKILL (#1889)")
    try:
        proc.kill()
        return proc.wait(timeout=KILL_WAIT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None


_NO_EXPAND: list[str] | None = None


def no_expand() -> list[str]:
    """["--expand-environment=no"] where systemd-run has it (systemd >= 254), else []. Without it systemd-run
    expands ${VAR} in the job's arguments from its own environment and turns $$ into $: `sh -c 'A=5; exit ${A}'`
    exited 0, `kill $$` failed (#1879)."""
    global _NO_EXPAND
    if _NO_EXPAND is None:
        try:
            out = subprocess.run(["systemd-run", "--help"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        _NO_EXPAND = ["--expand-environment=no"] if "--expand-environment" in out else []
    return _NO_EXPAND


def exit_code(rc: int) -> int:
    """heavy's exit code for the job's returncode: a signal kill (-N) gives 128 + N, as a shell does (#1879)."""
    return 128 - rc if rc < 0 else rc


# ------------------------------------------------------------- heavy stop (#1071)
# "Pause big jobs (e.g. for a demo)": stop the jobs that agents run through heavy, by job, class or all that are not
# prod. Only the job's own scope (heavy-<class>-<pid>.scope), its labelled containers, or (a job that still waits) its
# heavy process. Never a parent unit, never a unit found by a pid lookup, never discord-agent*.service: on 2026-12-08
# `systemctl --user freeze <unit of pid X>` froze the harness for 40 min (the job ran in the bot's cgroup). Stopped,
# not paused: a paused (SIGSTOP) CUDA process keeps its GPU memory.
_JOB_UNIT = re.compile(r"heavy-[a-z0-9-]+-\d+")


def _stops() -> Path:
    return DIR / "stops.jsonl"


def _stop_mark(pid: int) -> Path:
    return DIR / "stop" / f"{pid}.json"


def _take_stop_mark(pid: int) -> dict | None:
    """The `heavy stop` record of this heavy process (and remove it); None if nobody stopped it."""
    p = _stop_mark(pid)
    try:
        rec = json.loads(p.read_text())
        p.unlink(missing_ok=True)
        return rec
    except (OSError, ValueError):
        return None


def _is_heavy(pid) -> bool:
    """Is pid a heavy process (not this one)? A reused pid of another program is not."""
    try:
        return int(pid) != os.getpid() and b"heavy" in Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, TypeError, ValueError):
        return False


def jobs() -> list[dict]:
    """The heavy jobs that run or wait now: {state: running|waiting, class, unit, pid, prio, who, name, ...}.
    Holds (name "hold: ...", e.g. the map updater's build holds) are listed with hold=True."""
    out = []
    for h in holders():
        out.append({**h, "state": "running", "class": str(h.get("slot", "")).split(".")[0],
                    "hold": (h.get("name") or "").startswith("hold:")})
    running = {j.get("pid") for j in out}
    for w in waiting():
        if w.get("pid") not in running:
            out.append({**w, "state": "waiting", "hold": (w.get("name") or "").startswith("hold:")})
    return out


def _label(j: dict) -> str:
    age = int((time.time() - float(j.get("since") or time.time())) / 60)
    return (f"{j.get('unit') or 'pid ' + str(j.get('pid'))} ({j['state']}, {j.get('class')}, "
            f"{j.get('prio') or 'normal'}, {j.get('who')}, {age} min): {j.get('name') or j.get('cmd', '')[:80]}")


def _matches(j: dict, sel: str) -> bool:
    sel = sel.removesuffix(".scope")
    return sel in (j.get("unit"), str(j.get("pid")), j.get("name")) or (
        len(sel) >= 3 and sel.lower() in (j.get("name") or "").lower())


def select(names: list[str], cls: str | None, all_nonprod: bool) -> tuple[list[dict], list[str], list[str]]:
    """(jobs to stop, skip lines, selectors that match no job). A job named explicitly is stopped also when it is
    prod or a hold run by heavy; --class and --all-nonprod skip prod jobs and holds."""
    chosen, skipped, unknown = [], [], []
    js = jobs()
    for n in names:
        hit = [j for j in js if _matches(j, n)]
        if not hit:
            unknown.append(n)
        chosen += [j for j in hit if j not in chosen]
    if cls or all_nonprod:
        for j in js:
            if j in chosen or (cls and j.get("class") != _cls(cls)):
                continue
            if j.get("hold"):
                skipped.append(f"skipped (a hold, not a job; name it to stop it): {_label(j)}")
            elif j.get("prio") == "prod":
                skipped.append(f"skipped ([prod]: name it to stop it): {_label(j)}")
            else:
                chosen.append(j)
    out = []
    for j in chosen:
        unit = str(j.get("unit") or "")
        if not _JOB_UNIT.fullmatch(unit):  # e.g. a build hold of the map updater: its own program
            skipped.append(f"skipped (not a heavy job: {unit or 'no unit'}; its owner {j.get('who')} stops it): "
                           f"{_label(j)}")
        else:
            out.append(j)
    return out, skipped, unknown


def _rerun(j: dict) -> str:
    if j.get("rerun"):
        return (f"cd {shlex.quote(j['cwd'])} && " if j.get("cwd") else "") + j["rerun"]
    return f"unknown (started before heavy recorded it); the command was: {j.get('cmd', '?')}"


def stop_job(j: dict, by: str, why: str) -> str:
    """Stop one job: its own scope and labelled containers (running), or its heavy process (waiting). Returns
    what was done. Only units named heavy-<class>-<pid>: never a parent unit, never the harness."""
    rec = {"ts": time.time(), "by": by, "why": why, "unit": j.get("unit"), "pid": j.get("pid"),
           "class": j.get("class"), "prio": j.get("prio"), "who": j.get("who"), "name": j.get("name"),
           "cmd": j.get("cmd"), "state": j["state"], "rerun": _rerun(j)}
    if j["state"] == "running":
        unit = str(j.get("unit"))
        if not _JOB_UNIT.fullmatch(unit):  # select() checks this; a second check, as it stops processes
            return f"not stopped: {unit} is not a heavy job's scope"
        if _is_heavy(j.get("pid")):
            try:  # heavy logs the job as stopped by `heavy stop`
                _stop_mark(int(j["pid"])).parent.mkdir(parents=True, exist_ok=True)
                _stop_mark(int(j["pid"])).write_text(json.dumps({k: rec[k] for k in ("ts", "by", "why")}))
            except (OSError, ValueError):
                pass
        if j.get("class") == "colab":  # #1573: no local scope; its heavy process stops the Colab runtime on SIGTERM
            if not _is_heavy(j.get("pid")) or not unit.endswith(f"-{j.get('pid')}"):
                return f"not stopped: pid {j.get('pid')} is not the heavy process of {unit}"
            try:
                os.kill(int(j["pid"]), signal.SIGTERM)
            except OSError as e:
                return f"not stopped: kill {j.get('pid')}: {e}"
            done = f"stopped {unit}: its heavy process stops the Colab runtime"
        else:
            if not _stop_unit(unit):  # systemctl --user stop <unit>.scope; docker stop of label heavy.unit=<unit>
                return f"not stopped: {unit}.scope is still live after SIGKILL (#1889)"
            done = f"stopped {unit}.scope and its labelled containers"
    else:
        pid = j.get("pid")
        if not _JOB_UNIT.fullmatch(str(j.get("unit"))) or str(j.get("unit")).rsplit("-", 1)[-1] != str(pid):
            return f"not stopped: pid {pid} is not the heavy process of a job"
        if not _is_heavy(pid):
            return f"not stopped: pid {pid} is not a heavy process (it ended?)"
        try:
            os.kill(int(pid), signal.SIGTERM)  # it only waits: no scope yet
        except OSError as e:
            return f"not stopped: kill {pid}: {e}"
        done = f"stopped the waiting heavy process {pid}"
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        with _stops().open("a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    return done


def stop_main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="heavy stop", description="Stop heavy jobs (e.g. to free the machine for a demo): only each job's own "
        "scope, its labelled containers or its waiting heavy process. Never a systemd unit found by a pid lookup.")
    ap.add_argument("jobs", nargs="*", help="a job's unit (heavy-<class>-<pid>), heavy pid, name, or part of its name")
    ap.add_argument("--class", dest="cls", help="every job of this class (prod jobs and holds only when named)")
    ap.add_argument("--all-nonprod", action="store_true", help="every job that is not [prod] and not a hold")
    ap.add_argument("--why", default="", help="why, for the log and the job's owner (e.g. 'demo 12-09 10:00')")
    ap.add_argument("--dry-run", action="store_true", help="only list what would be stopped")
    a = ap.parse_args(argv)
    if not (a.jobs or a.cls or a.all_nonprod):
        ap.print_usage(sys.stderr)
        print("heavy stop: name a job, --class C or --all-nonprod (see `heavy status`)", file=sys.stderr)
        return 2
    chosen, skipped, unknown = select(a.jobs, a.cls, a.all_nonprod)
    by = os.environ.get("WORKLOG_WORKER") or os.environ.get("USER", "?")
    gpu = False
    for j in chosen:
        if a.dry_run:
            print(f"would stop: {_label(j)}\n  rerun: {_rerun(j)}")
            continue
        done = stop_job(j, by, a.why)
        gpu = gpu or j.get("class") in GPU_CLASSES
        print(f"{_label(j)}\n  {done}\n  rerun: {_rerun(j)}")
    for line in skipped:
        print(line)
    for n in unknown:
        print(f"heavy stop: no running or waiting job matches {n!r} (see `heavy status`)", file=sys.stderr)
    if not chosen and not unknown:
        print("nothing to stop")
    if gpu and (free := gpu_free_gib()) is not None:
        print(f"gpu memory now: {free:.1f} GiB free")
    return 1 if unknown else 0


def recent_stops(hours: float = 24) -> list[dict]:
    try:
        lines = _stops().read_text().splitlines()[-200:]
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if time.time() - float(r.get("ts") or 0) < hours * 3600:
            out.append(r)
    return out


def status() -> str:
    lines = []
    for cls, n in sorted(slots().items()):
        held = holders(cls)
        lines.append(f"{cls}: {len(held)}/{n} slots in use")
        for h in held:
            age = int((time.time() - h.get("since", time.time())) / 60)
            lines.append(f"  {h.get('who')} for {age} min, {h.get('unit')}"
                         + (f" [{h['prio']}]" if h.get("prio") not in (None, "normal") else "")
                         + (" [idle-GPU slot, #1181]" if h.get("idle_slot") else "")
                         + f": {h.get('name') or h.get('cmd', '')[:100]}")
    lines += gpu_status()
    try:
        from . import heavy_io
        if heavy_io.mode() != "off":
            lines += heavy_io.status_lines()
    except Exception as e:  # noqa: BLE001  status must not fail on this part
        lines.append(f"disk budget: ? ({e})")
    try:
        from . import heavy_gov
        lines += heavy_gov.status_lines()
    except Exception as e:  # noqa: BLE001  status must not fail on this part
        lines.append(f"pressure profile: ? ({e})")
    try:
        from . import selfheal
        lines += selfheal.status_lines()
    except Exception as e:  # noqa: BLE001  status must not fail on this part
        lines.append(f"self-heal loop: ? ({e})")
    lines.append(f"RAM admission (#2102, HEAVY_RAM_ADMIT): {ram_mode()}")
    if ram_mode() == "fit":
        lines.append(ram_fit_status())
    try:
        from . import heavy_ram
        lines += heavy_ram.status_lines()
    except Exception as e:  # noqa: BLE001  status must not fail on this part
        lines.append(f"RAM preemption: ? ({e})")
    if _gpu_mode() != "off":  # #1906
        try:
            from . import heavy_gpu
            lines += heavy_gpu.status_lines()
        except Exception as e:  # noqa: BLE001  status must not fail on this part
            lines.append(f"gpu scheduler: ? ({e})")
    if "colab" in slots():
        try:
            from . import heavy_colab
            lines += heavy_colab.status_lines()
        except Exception as e:  # status must not fail on the Colab part
            lines.append(f"colab: ? ({e})")
    why = gate()
    lines.append(f"gate: {'closed: ' + why if why else 'open'}")
    for h in holds():
        peak = f"up to {h['peak'] / GIB:.0f} GiB" if h["peak"] is not None else "no declared peak"
        lines.append(f"hold: {h['reason']}: {peak}; jobs start only if they fit next to it"
                     + (f"; passes kinds {','.join(h['pass_kinds'])}" if h["pass_kinds"] else "")
                     + (f"; passes prio {','.join(h['pass_prio'])}" if h["pass_prio"] else "")
                     + (f"; blocks prio {','.join(h['block_prio'])} (also small jobs)" if h["block_prio"] else ""))
    for w in waiting():
        age = int((time.time() - w.get("since", time.time())) / 60)
        lines.append(f"waiting: {w.get('who')} ({w.get('class')}, {w.get('prio') or 'normal'}, {w.get('mem', '?')}, {age} min) "
                     f"{w.get('name') or w.get('cmd', '')[:60]}: waits: {w.get('why')}")
    for r in recent_stops()[-10:]:
        lines.append(f"stopped {time.strftime('%m-%d %H:%M', time.localtime(r['ts']))} by {r.get('by')}"
                     + (f" ({r['why']})" if r.get("why") else "") + f": {r.get('unit') or r.get('pid')} "
                     f"{r.get('name') or (r.get('cmd') or '')[:60]}; rerun: {r.get('rerun')}")
    lines.append("stop jobs (e.g. for a demo): heavy stop <job>|--class C|--all-nonprod [--why ...] [--dry-run]")
    return "\n".join(lines)


def user_bus_env(env: dict | None = None) -> dict:
    """Set the user bus defaults that `systemd-run --user` and `systemctl --user` need (#2341).

    A cron job has no XDG_RUNTIME_DIR and no DBUS_SESSION_BUS_ADDRESS; without them `systemd-run --user` fails
    ("Failed to connect to bus"). If unset or empty: XDG_RUNTIME_DIR=/run/user/<uid> and
    DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus. A value that is set stays. Changes env (default
    os.environ) in place, so every child process of heavy gets the values; returns env."""
    env = os.environ if env is None else env
    if not env.get("XDG_RUNTIME_DIR"):
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={env['XDG_RUNTIME_DIR']}/bus"
    return env


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    user_bus_env()  # #2341: cron callers have no user bus env; systemd-run --user and systemctl --user need it
    if argv[:1] == ["status"]:
        print(status())
        return 0
    if argv[:1] == ["stop"]:
        return stop_main(argv[1:])
    if argv[:1] == ["colab-login"]:
        from . import heavy_colab
        return heavy_colab.login()
    if argv[:1] == ["gpu-check"]:  # #1906: the 1-min health check (heavy-gpu-check.timer)
        from . import heavy_gpu
        st = heavy_gpu.check()
        print(json.dumps({k: st[k] for k in ("mode", "util_mean", "waiting", "idle_wait_s", "idle_fit_s", "fired",
                                             "actions")}))
        return 0
    if argv[:1] == ["gpu-monitor"]:  # #1906: the monitor in its own process (heavy-gpu-check.timer starts it)
        from . import heavy_gpu
        return heavy_gpu.run_monitor()
    if argv[:1] == ["gpu-report"]:  # #1906: the numbers of a shadow period
        from . import heavy_gpu
        hours = float(argv[1]) if len(argv) > 1 else 24.0
        print(json.dumps(heavy_gpu.report(hours), indent=1))
        return 0
    if argv[:1] == ["sweep"]:
        print("\n".join(sweep()) or "nothing to stop")
        return 0
    if "--" not in argv:
        print(__doc__, file=sys.stderr)
        return 2
    i = argv.index("--")
    ap = argparse.ArgumentParser(prog="heavy", add_help=True)
    ap.add_argument("--class", dest="cls", default="default", help="slot class (video-decode, gpu, ml-cpu, ...)")
    ap.add_argument("--mem", default=config.HEAVY_MEM, help="memory limit, e.g. 8G")
    ap.add_argument("--swap", default=config.HEAVY_SWAP, help="swap limit, the scope's MemorySwapMax (default "
                    "$HEAVY_SWAP, else 0: no swap, #2672; e.g. --swap 1G)")
    ap.add_argument("--cpus", type=float, help="CPU limit in cores")
    ap.add_argument("--name", default="", help="a short label for status and the log")
    ap.add_argument("--input", action="append", default=[], metavar="PATH",
                    help="an input file or folder, for the log (repeatable; existing-file arguments are added)")
    ap.add_argument("--max-wait", type=float, default=4 * 3600, help="seconds to wait for a slot and room")
    ap.add_argument("--force", action="store_true", help="start even if system health is warn")
    ap.add_argument("--prio", choices=sorted(PRIOS), help="prod, normal or low (default: $HEAVY_PRIO, else normal)")
    ap.add_argument("--gpu-mem", type=float, help="GPU memory bound of the job in GiB (class gpu; default "
                    "$HEAVY_GPU_MEM_GIB, else 4.5)")
    ap.add_argument("--kind", help="the job's kind, for holds with --pass-kinds (default: $HEAVY_KIND)")
    ap.add_argument("--pass-kinds", default="", help="hold only: comma list of job kinds that pass this hold")
    ap.add_argument("--pass-prio", default="", help="hold only: comma list of priorities that pass this hold")
    ap.add_argument("--block-prio", default="", help="hold only: comma list of priorities that wait, small jobs too")
    ap.add_argument("--block-classes", default="", help="hold only (#1906): the classes that --block-prio blocks "
                    "(with HEAVY_GPU_SCHED=on a GPU job waits for --block-prio only if its class is named here)")
    ap.add_argument("--until", default="", help="hold only (#1906): the hold's end, a Unix time or a duration "
                    "(90m, 6h, 2d); default HEAVY_HOLD_DEFAULT_H (12 h) when HEAVY_GPU_SCHED=on")
    ap.add_argument("--resumable", action="store_true", help="(#2357) the job resumes its work when it runs "
                    "again (e.g. it skips the outputs it has): a prod GPU job that waited HEAVY_GPU_PROD_PREEMPT_MIN for "
                    "GPU memory may stop it, and it goes back into the queue at once; so may any GPU job that does not "
                    "rank below it while the pressure governor has it paused (HEAVY_GPU_PAUSED_PREEMPT_MIN, #2757). A job of any "
                    "class may be stopped while the available RAM stays low (HEAVY_RAM_PREEMPT_MIN, #2784). It "
                    "gets SIGTERM and must not exit 0 then, else it counts as done (default: $HEAVY_RESUMABLE=1)")
    ap.add_argument("--protect-compute", action="store_true", help="(#2807) the job uses the GPU in short bursts (a call "
                    "AI): one GPU use stops all running GPU jobs of a lower --prio (SIGSTOP), also normal jobs, until 60 s "
                    "without use. Needs HEAVY_GPU_SCHED=on. For a whole class: HEAVY_GPU_PROTECT_CLASSES")
    ap.add_argument("--pausable", action="store_true", help="GPU job (#1906): the job tolerates a pause (CUDA "
                    "checkpoint + SIGSTOP) when the GPU memory runs low: no live network streams, no cross-job "
                    "locks, no docker (default: $HEAVY_PAUSABLE=1)")
    ap.add_argument("--preempt", choices=("requeue", "never"), help="GPU job (#1906): requeue (stop and run again "
                    "later; default for low and normal) or never (a long job that must not restart; default for prod)")
    ap.add_argument("--disk", help="the disk the job reads or writes much (work item 2535): nvme, hdd or none; the "
                    "job waits for its share of the disk budget (HEAVY_DISK_BUDGET) and is slowed while the disk is "
                    "busy and it uses more (default: the disk of its class, HEAVY_DISK_CLASSES)")
    ap.add_argument("--io-mb", type=float, help="the job's share of the disk budget in MB/s (default: "
                    "HEAVY_DISK_JOB_MB of the disk)")
    ap.add_argument("--gpu", help="class colab: the Colab GPU, T4 (default) or L4; A100/H100/G4 need the user's OK")
    ap.add_argument("--colab-in", action="append", default=[], metavar="PATH",
                    help="class colab: a file or folder to upload (repeatable; default: the working folder)")
    ap.add_argument("--colab-out", default="colab-out", metavar="DIR",
                    help="class colab: the job writes here ($HEAVY_COLAB_OUT); downloaded to DIR after the job")
    ap.add_argument("--colab-allow-big", action="store_true",
                    help="class colab: ask for A100/H100/G4 (also needs HEAVY_COLAB_BIG_OK=1, set by the user)")
    a = ap.parse_args(argv[:i])
    if not argv[i + 1:]:
        print("heavy: no command after --", file=sys.stderr)
        return 2
    if _cls(a.cls) == "colab":
        from . import heavy_colab
        return heavy_colab.run(argv[i + 1:], a.gpu or "T4", a.colab_in, a.colab_out, a.colab_allow_big,
                               a.max_wait, a.name, a.prio)
    if a.gpu or a.colab_in or a.colab_allow_big:
        print("heavy: --gpu, --colab-in and --colab-allow-big are for --class colab", file=sys.stderr)
        return 2
    try:
        from .heavy_gpu import parse_until
        until = parse_until(a.until)
    except ValueError as e:
        print(f"heavy: {e}", file=sys.stderr)
        return 2
    try:
        from .heavy_io import job_disk
        job_disk(_cls(a.cls), a.disk)
    except ValueError as e:
        print(f"heavy: {e}", file=sys.stderr)
        return 2
    return run(a.cls, argv[i + 1:], a.mem, a.swap, a.cpus, a.max_wait, a.force, a.name, a.input, a.prio,
               a.gpu_mem, a.kind, a.pass_kinds, a.pass_prio, a.block_prio, a.pausable, a.preempt, until,
               a.block_classes, a.resumable, a.disk, a.io_mb, a.protect_compute)


if __name__ == "__main__":
    sys.exit(main())
