# Design: host-local GPU and memory lock on gx10-645d

Work item 2431. Status: design only. Nothing is built or installed.

## Decisions for you

1. Accept option A (a root-owned daemon on a Unix socket) as the design to build. Option B is the fallback if you do not want a daemon.
2. Set the capacity: 1 GPU unit and a memory budget. We propose 100 GiB of the 121 GiB MemTotal.
3. Decide what heavy does when the daemon socket is missing. We propose "fail closed": heavy does not start a GPU job.
4. Accept the known gap: a lease does not cover a detached rootful Docker container (`docker run -d`).

## Problem

Two OS users share the GPU of gx10-645d. User `jcl5m1` runs `heavy` (harness/heavy.py). User `arnab` runs a job queue.
Each side must see who holds the GPU and how much memory the holder needs.
The requirements are:

- One narrow interface: acquire, check and release of the GPU plus a memory amount.
- No user reads or writes the private state of the other user. No user writes a private file of the other user. There is no shared credential.
- The lock names the holder.
- The lock never frees capacity on a timeout while the workload can still be alive. The release follows the liveness of the holder process or cgroup.

## Facts about gx10-645d (read-only check, 2026-12-28)

- GPU: NVIDIA GB10, driver 580.142, compute mode Default. `nvidia-smi` gives no `memory.total`: the GPU uses the unified system memory.
- MemTotal is 121.6 GiB. Swap is 63 GiB.
- Kernel 6.17.0-1014-nvidia. systemd 255. `/sys/fs/cgroup` is cgroup2. Python has `os.pidfd_open`.
- `jcl5m1` is uid 1000. `arnab` is uid 1001. Linger is on for both users.
- Both users are in the group `sudo`. Thus the separation in this design is a policy between cooperating users. It does not stop a user who uses sudo.

Because the memory is unified, "GPU memory" and "RAM" are one pool. The lease amount is an admission budget. It is not a measured value.
We did not verify that the memory cgroup charges all CUDA allocations on GB10.

## How heavy holds slots now

- A slot is an `flock` on `data/heavy/<class>.<n>.lock`. The heavy process holds the lock while the job runs. The slot file contains the holder info (pid, who, name) as JSON.
- `holders()` finds the holders: a file that it cannot lock with `LOCK_SH | LOCK_NB` is held.
- The job runs in its own scope `heavy-<class>-<pid>` (`systemd-run --user --scope`), with `MemoryMax` from `--mem`.
- `slot.release()` occurs in a `finally` block after `_stop_unit()` stops the scope and the labelled containers.
- Gap now: if the heavy process gets SIGKILL, the kernel drops the flock at once. The job gets SIGTERM (PR_SET_PDEATHSIG), but its children and its containers can continue. Thus the slot can be free while the workload is alive.
- All slot files are in a directory of `jcl5m1`. User `arnab` cannot use them without cross-user access.

The design below keeps the heavy slots as they are. It adds one host lock step for GPU classes on a host where the host lock is configured.

## Common terms

- **Lease**: one grant of capacity. A lease has: id, uid, user name, label, gpu (0 or 1), mem_gib, since, and the bound cgroup.
- **Capacity**: the GPU units and the memory budget. Root sets them in a config file.
- **Bound cgroup**: the cgroup of the workload. The lease stays while this cgroup contains a process.
- **Holder**: the user and label of a lease. Every user can read the holder of every lease. The label is public. Do not put secrets in it.

## Option A: root-owned daemon on a Unix socket (recommended)

### Install (root, once)

- A small program `gpulockd` (Python, standard library only) and a client `gpulock`.
- `gpulock.socket`: `ListenStream=/run/gpulock/gpulock.sock`, `SocketMode=0666`. Any local user can connect.
- `gpulock.service`: `User=root`, `ProtectSystem=strict`, `RuntimeDirectory=gpulock`, `RuntimeDirectoryPreserve=yes`, `FileDescriptorStoreMax=64`. Socket activation starts it.
- `/etc/gpulock.conf`: `gpu_units=1`, `mem_gib=100`.
- The state file `/run/gpulock/state.json` is root-owned with mode 0600. No user can read or write it.

### Interface

One JSON request per line on the socket. The daemon gets the uid and a pidfd of the caller from the kernel (`SO_PEERCRED` and `SO_PEERPIDFD`). The caller sends no credential.

- `acquire {gpu, mem_gib, label, wait_s}`: The daemon finds the cgroup of the caller (from the pidfd and `/proc/<pid>/cgroup`). Then it checks that the pidfd is still alive, so the read has no race. It refuses a cgroup that is a slice or the root cgroup. If the free capacity is sufficient, it writes the lease to the state file and then replies `{ok, lease_id}`. Else it replies `{ok: false, holders: [...]}`. With `wait_s > 0`, it keeps the request in a FIFO queue for at most `wait_s` seconds. The wait limit applies only to the waiter. It never applies to a held lease.
- `check {}` or `check {lease_id}`: The reply gives the capacity, the free capacity and the public fields of each lease (user, label, gpu, mem_gib, since, cgroup alive). It can also give `memory.max` of the bound cgroup, so a reader sees a lease whose limit is above its amount.
- `release {lease_id}`: Only the uid of the lease can release it. Root can release a lease with `--force`. A release frees the capacity at once.

### Liveness

- The lease is bound to the cgroup of the caller. The daemon stores the cgroup path and the cgroup id (the inode number on cgroup2). A cgroup id is not reused during one boot.
- The daemon watches `cgroup.events` of each bound cgroup with inotify. When `populated` becomes 0, or the cgroup is removed, the daemon frees the lease.
- There is no timeout on a held lease. A hung workload keeps its lease. A person stops the workload, or root releases the lease with `--force`.
- The daemon never uses a PID as the proof of liveness. Thus PID reuse has no effect.

### Failure cases

- **Holder crash**: The processes of the workload end. The cgroup becomes empty. The daemon frees the lease. If a child process continues, the cgroup is not empty, and the lease stays. This is the safe direction.
- **Daemon crash or restart**: systemd keeps the socket open, so a client waits and does not fail. At start, the daemon reads the state file. For each lease, it opens the cgroup by path and compares the cgroup id. If the id is the same and the cgroup is populated, the lease stays. Else the daemon frees it. If the state file is not valid, the daemon refuses all acquires and logs an error (fail closed). It does not free capacity it cannot verify.
- **Daemon not installed or stopped**: `acquire` fails. Each client must then not start GPU work (fail closed, see decision 3).
- **Reboot**: `/run` is a tmpfs, so the state is empty. All workloads ended with the reboot, so an empty state is correct.
- **PID reuse**: The design uses pidfds and cgroup ids only. Neither is reused during one boot.
- **Detached rootful Docker container**: Docker puts it in `/system.slice/docker-<id>.scope`, outside the bound cgroup. The lease does not see it. A foreground `docker run` client stays in the bound cgroup, so its lease stays. A `docker run -d` container needs a process in the bound cgroup that waits for it (`docker wait <id>`).

### How heavy calls it

Heavy wraps the job command inside its scope:

```
systemd-run --user --scope --unit heavy-gpu-<pid> -p MemoryMax=<mem> -- \
    gpulock exec --gpu 1 --mem-gib <N> --label "heavy <name> (<who>)" --wait-s 0 -- <cmd>
```

- `gpulock exec` runs in the scope. It acquires a lease, so the bound cgroup is the scope `heavy-gpu-<pid>`. Then it calls `exec` on the job command. The PID and the cgroup do not change.
- Heavy needs no release call. The lease ends when the scope is empty. Heavy already uses `--collect`, so systemd removes the scope.
- If the lease is not free, `gpulock exec` exits with code 75. Heavy treats this as a new wait reason `host-lock`. It shows the holder from `gpulock check` in its wait message, and it waits as for a slot.
- Before it starts the scope, heavy can call `check` to avoid a start that fails. A race is not a problem, because `exec` fails cleanly.
- Configuration: `HEAVY_HOST_LOCK=/run/gpulock/gpulock.sock` on gx10-645d only. Other hosts do not change.
- The memory amount is `--gpu-mem` if heavy has it, else `--mem`. `MemoryMax` stays the enforcement of that amount.

Arnab's queue calls it in the same way. Each job runs in its own scope or unit (`systemd-run --user --scope` or `--unit`), with `gpulock exec` as the first command. If the queue runs jobs in its own long-lived service cgroup, the lease stays for the life of that service. This is safe but holds capacity too long.

## Option B: flock on root-owned lock files in a shared directory

### Install (root, once)

A `tmpfiles.d` entry creates these at each boot:

- `/run/gpulock/` with mode 0755, owner root.
- `gpu.lock`, `admit.lock` and `mem.<n>.lock` (one file for each 4 GiB unit, 25 files for 100 GiB). Mode 0444, owner root.
- `/run/gpulock/holders/` with mode 1777 (sticky). Each user writes only its own files there.

`flock` works on a read-only file descriptor. Thus no user has write access to a lock file.

### Interface

- **Acquire**: Take `admit.lock` (`LOCK_EX`). Try `LOCK_EX | LOCK_NB` on `gpu.lock` and on k free `mem.<n>.lock` files. If all succeed, write `holders/<uid>-<pid>.json` with the label and the file names. Release `admit.lock`. If one fails, close all and wait.
- **Check**: Test each file with `LOCK_SH | LOCK_NB`, as `heavy.holders()` does now. The kernel names the PID of each lock in `/proc/locks` (`lslocks`). The uid of that PID names the holder. The holder file gives the label.
- **Release**: Close the file descriptors. The kernel drops the lock when the last descriptor of the open file closes.

### Liveness and failure cases

- The lock lives while some process has the file descriptor open. Heavy must pass the descriptors to the job (no `O_CLOEXEC`, `pass_fds` in `subprocess`).
- **Holder crash**: The kernel drops the lock at once. If the job did not get the descriptors, or if it closes all inherited descriptors (many launchers and daemons do this), the lock is free while the workload is alive. This breaks the main requirement.
- **Detached Docker container**: It never has the descriptors. The same gap as above.
- **Daemon restart**: Not applicable. There is no daemon.
- **Reboot**: `/run` is empty, and tmpfiles.d creates the files again. Correct.
- **PID reuse**: The kernel holds the lock on the open file, not on a PID. A stale holder file can name an old PID. Readers must trust `/proc/locks`, not the holder file.
- The holder file is written by the holder. A user can omit it or write a wrong label. The kernel PID in `/proc/locks` is the only true holder name.
- The memory amount is coarse (4 GiB units), and one acquire takes many locks.

Option B needs no program as root. It is weaker on liveness and on the holder name.

## Option C: systemd slices and cgroup v2 memory limits

- A root-owned `gpu.slice` with `MemoryMax=100G` can limit the sum of the memory of all GPU work.
- A user manager cannot put a unit in a system slice. Root must allow it with a polkit rule for `org.freedesktop.systemd1.manage-units`. That rule lets a user start a unit as another uid. This breaks the separation of users.
- A slice limits memory. It does not admit or refuse a job. Two jobs start, and the OOM killer stops one of them later.
- The slice does not name a holder and has no GPU exclusion.

Option C is not a lock. Its useful part is already in A: each holder runs its job in its own scope with `MemoryMax` equal to the lease amount, and the scope is the liveness anchor.

## Other options not chosen

- **NVIDIA compute mode `EXCLUSIVE_PROCESS`**: It allows only one CUDA process. It does not name a holder, it has no memory amount, and it breaks jobs that use more than one process.
- **A file in the home directory of one user**: This needs cross-user write access. The requirements forbid it.

## Comparison

| Property | A: daemon | B: flock files | C: slices |
|---|---|---|---|
| Narrow acquire, check, release | yes | yes, in a client library | no admission |
| Holder name from the kernel | yes (`SO_PEERCRED`) | yes (`/proc/locks` PID) | no |
| No free while the workload lives | yes (cgroup populated) | no (fd can close early) | not applicable |
| Memory amount | exact GiB | 4 GiB units | limit only |
| Cross-user write | none | none (sticky holder dir) | needs a polkit rule |
| Root installs | daemon, socket, service, config | one tmpfiles.d file | slice and polkit rule |
| Daemon restart | state file and cgroup id check | not applicable | not applicable |

## Recommendation

Build option A. Use the cgroup of the caller as the bound cgroup. Free a lease only on an explicit release by its uid, on a root `--force`, or when the bound cgroup is empty or removed. Use no timeout on a held lease. Keep `MemoryMax` on each scope as the enforcement of the amount.

Heavy uses `gpulock exec` inside its job scope on gx10-645d. The heavy slots stay for the order of heavy jobs between them.

If Arnab's operations team does not want a daemon, use option B as an interim step. Then every GPU job must keep the inherited lock descriptors open for its full life.
