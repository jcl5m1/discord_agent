"""Disk IO: IO pressure, the top IO users (MB/s per cgroup, with owners) and how busy each disk is.

The health monitor (memmon, in the uptime monitor) uses this to tell a disk stall from a memory
stall: when a disk is saturated, tasks also wait in memory reclaim (page cache), so memory PSI
rises while much RAM is available. See health.cause().

    s = Sampler()
    s.sample()               # each tick: cheap (io.stat of the deepest cgroups, /proc/diskstats,
                             # thread io files only in the busiest cgroups)
    s.report(ctx)            # the rates since the previous sample, with owners (owners.Context)

Only sysfs and procfs are read: no scan of a disk.

Below an aggregate cgroup (here /user.slice: the io controller is not delegated to user@UID.service, so its
children have no io.stat) the IO is split per leaf cgroup (#2662): the memory.stat deltas of each leaf
(pswpout, pswpin: swap is charged to the cgroup, never to /proc/<pid>/io), its pending dirty and writeback
pages (file_dirty, file_writeback: the kernel flush threads write them later), and the sum of the
/proc/<pid>/io deltas of its processes. File writeback by the flush threads can not be split to a leaf
rate: only the pending pages show who dirtied them. The kernel totals (Dirty, Writeback, swap in/out)
come with the report, so a flush burst or swap storm is visible.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

CG_ROOT = Path("/sys/fs/cgroup")
PROC = Path("/proc")
PSI_PATH = Path("/proc/pressure/io")
DISKSTATS = Path("/proc/diskstats")
SYS_BLOCK = Path("/sys/block")
SYS_DEV = Path("/sys/dev/block")
TOP_N = 5
MIN_RATE = 1 << 20  # bytes/s: a cgroup under this is not an IO user
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
VMSTAT = PROC / "vmstat"
MEMINFO = PROC / "meminfo"
FLUSH_S = 30.0  # dirty pages are flushed within about this time (vm.dirty_expire_centisecs): pending -> rate
TOP_LEAVES = 3
_LEAF_KEYS = ("pswpout", "pswpin", "file_dirty", "file_writeback")
_SKIP_DISKS = ("loop", "ram", "zram", "sr", "fd")
_names: dict[str, str] = {}  # major:minor -> device name


def psi() -> tuple[float | None, float | None]:
    """IO pressure: (some avg10, full avg10), or (None, None) if the kernel has no PSI."""
    try:
        lines = PSI_PATH.read_text().splitlines()
    except OSError:
        return None, None
    vals: list = []
    for line in lines[:2]:
        try:
            vals.append(float(dict(x.split("=", 1) for x in line.split()[1:]).get("avg10", 0)))
        except ValueError:
            vals.append(None)
    vals += [None, None]
    return vals[0], vals[1]


def stalled() -> bool:
    """True while the disks stall: IO pressure (some avg10) at config.IO_STALL_PSI_PCT or more."""
    from . import config
    some, _full = psi()
    return some is not None and some >= config.IO_STALL_PSI_PCT


def dev_name(majmin: str) -> str:
    """sda, nvme0n1, or the LVM name (hdd12t-data) of a major:minor."""
    if majmin not in _names:
        name = majmin
        try:
            d = (SYS_DEV / majmin).resolve()
            name = d.name
            try:
                name = (d / "dm" / "name").read_text().strip() or name
            except OSError:
                pass
        except OSError:
            pass
        _names[majmin] = name
    return _names[majmin]


def _under_dm() -> set[str]:
    try:
        from .heavy import _under_dm as under
        return under()
    except Exception:
        return set()


def cgroup_bytes() -> tuple[dict[str, dict[str, tuple[int, int]]], set[str]]:
    """({cgroup path: {major:minor: (read bytes, written bytes)}}, the paths that are aggregates).

    io.stat of a parent cgroup includes its children, so only the deepest cgroups with io.stat are
    read. A cgroup whose children have no io controller (user@UID.service) is an aggregate: its
    processes are found with /proc/<pid>/io (proc_bytes). Unreadable or vanished files are skipped."""
    out: dict[str, dict[str, tuple[int, int]]] = {}
    agg: set[str] = set()
    skip = _under_dm()
    for root, dirs, _files in os.walk(CG_ROOT):
        if root == str(CG_ROOT) or any(os.path.exists(os.path.join(root, d, "io.stat")) for d in dirs):
            continue
        try:
            text = Path(root, "io.stat").read_text()
        except OSError:
            continue
        devs: dict[str, tuple[int, int]] = {}
        for line in text.splitlines():
            parts = line.split()
            if not parts or parts[0] in skip:
                continue  # the disk under an LVM volume: the volume's line has the same bytes
            try:
                f = dict(x.split("=", 1) for x in parts[1:] if "=" in x)
                devs[parts[0]] = (int(f.get("rbytes", 0)), int(f.get("wbytes", 0)))
            except ValueError:
                continue
        if devs:
            path = root[len(str(CG_ROOT)):]
            out[path] = devs
            if dirs:
                agg.add(path)
    return out, agg


def _io_bytes(path: Path) -> tuple[int, int]:
    """(read_bytes, write_bytes) of one /proc io file."""
    f = dict(line.split(": ", 1) for line in path.read_text().splitlines())
    return int(f["read_bytes"]), int(f["write_bytes"])


def proc_bytes(pids) -> dict[int, tuple[int, int]]:
    """{pid: (read bytes, written bytes)} (storage bytes) of these pids: the sum of the io files of its live threads.

    Do not use /proc/<pid>/io: when a child process is reaped, or a thread exits, the kernel adds its
    counters to the process counters. A parent that starts many children (harness.bot starts claude CLIs)
    then shows their IO as its own IO. /proc/<pid>/task/<tid>/io counts only the IO of that thread.
    If the task files are unreadable, /proc/<pid>/io is the fallback. Another user's process can be
    unreadable: it is left out."""
    out = {}
    for pid in pids:
        try:
            tids = [t for t in os.listdir(PROC / str(pid) / "task") if t.isdigit()]
            vals = [_io_bytes(PROC / str(pid) / "task" / t / "io") for t in tids]
            if vals:
                out[pid] = (sum(v[0] for v in vals), sum(v[1] for v in vals))
                continue
        except (OSError, ValueError, KeyError):
            pass  # a thread exited during the read, or no access: fall back to the process counters
        try:
            out[pid] = _io_bytes(PROC / str(pid) / "io")
        except (OSError, ValueError, KeyError):
            continue
    return out


def cgroup_procs(path: str, deep: bool = False) -> dict[int, str]:
    """{pid: its cgroup path} of the processes in a cgroup; with deep, also in its child cgroups."""
    out: dict[int, str] = {}
    top = CG_ROOT / path.lstrip("/")
    for root in ([r for r, _d, _f in os.walk(top)] if deep else [str(top)]):
        try:
            pids = Path(root, "cgroup.procs").read_text().split()
        except OSError:
            continue
        cg = root[len(str(CG_ROOT)):] or "/"
        out.update((int(p), cg) for p in pids if p.isdigit())
    return out


def swap_pages() -> tuple[int, int] | None:
    """(pswpin, pswpout) pages since boot, from /proc/vmstat, or None."""
    try:
        f = dict(line.split() for line in VMSTAT.read_text().splitlines() if line.startswith(("pswpin ", "pswpout ")))
        return int(f["pswpin"]), int(f["pswpout"])
    except (OSError, KeyError, ValueError):
        return None


def leaf_stats(path: str) -> dict[str, dict[str, int]]:
    """{leaf cgroup path: {pswpout, pswpin (pages), file_dirty, file_writeback (bytes)}} of the leaf cgroups
    below path (cgroups without child cgroups). Only memory.stat of the leaves is read."""
    out: dict[str, dict[str, int]] = {}
    top = CG_ROOT / path.lstrip("/")
    for root, dirs, _files in os.walk(top):
        if dirs:
            continue
        try:
            text = Path(root, "memory.stat").read_text()
        except OSError:
            continue
        vals = {}
        for line in text.splitlines():
            k, _, v = line.partition(" ")
            if k in _LEAF_KEYS:
                try:
                    vals[k] = int(v)
                except ValueError:
                    pass
        out[root[len(str(CG_ROOT)):]] = vals
    return out


def leaf_rates(lv0: dict, lv1: dict, procs: dict[int, str], pr0: dict, pr1: dict, dt: float,
               n: int = TOP_LEAVES) -> list[dict]:
    """The top n leaf cgroups of an aggregate cgroup by IO, biggest first.

    Per leaf: swap out/in MB/s (memory.stat deltas), the read/write MB/s of its processes (/proc io deltas),
    and its pending dirty + writeback pages (MB). Rank: rates + pending / FLUSH_S (pending pages are flushed
    within about FLUSH_S). pid: the process of the leaf with the most IO, if one has a rate."""
    per: dict[str, list] = {}  # leaf -> [proc read B/s, proc write B/s, best pid, its rate]
    for pid, cg in procs.items():
        if pid in pr0 and pid in pr1:
            r = max(pr1[pid][0] - pr0[pid][0], 0) / dt
            w = max(pr1[pid][1] - pr0[pid][1], 0) / dt
            e = per.setdefault(cg, [0.0, 0.0, None, 0.0])
            e[0], e[1] = e[0] + r, e[1] + w
            if r + w > e[3] and r + w >= MIN_RATE:
                e[2], e[3] = pid, r + w
    out = []
    for leaf, v1 in lv1.items():
        v0 = lv0.get(leaf)
        if v0 is None:
            continue  # a new leaf: no rate yet
        so = max(v1.get("pswpout", 0) - v0.get("pswpout", 0), 0) * PAGE / dt
        si = max(v1.get("pswpin", 0) - v0.get("pswpin", 0), 0) * PAGE / dt
        pending = v1.get("file_dirty", 0) + v1.get("file_writeback", 0)
        prd, pwr, pid, _ = per.get(leaf, [0.0, 0.0, None, 0.0])
        score = so + si + prd + pwr + pending / FLUSH_S
        if score < MIN_RATE:
            continue
        out.append({"cgroup": leaf, "score": score, "swap_out_mbs": round(so / 1e6, 1), "swap_in_mbs": round(si / 1e6, 1),
                    "write_mbs": round(pwr / 1e6, 1), "read_mbs": round(prd / 1e6, 1),
                    "pending_mb": round(pending / 1e6), "pid": pid})
    out.sort(key=lambda x: -x["score"])
    for x in out:
        del x["score"]
    return out[:n]


def _cg_rates(cg0: dict, cg1: dict, dt: float) -> dict[str, tuple[float, float, dict]]:
    """{cgroup path: (read bytes/s, written bytes/s, {major:minor: (read, written bytes)})} between two samples."""
    out = {}
    for path, devs in cg1.items():
        before = cg0.get(path)
        if before is None:
            continue
        per = {d: (max(r - before.get(d, (r, w))[0], 0), max(w - before.get(d, (r, w))[1], 0))
               for d, (r, w) in devs.items()}
        out[path] = (sum(v[0] for v in per.values()) / dt, sum(v[1] for v in per.values()) / dt, per)
    return out


def _attribute(path: str, rd: float, wr: float, device: str, procs: dict[int, str],
               pr0: dict, pr1: dict, dt: float) -> list[dict]:
    """The IO users of one busy cgroup: its processes that do the IO (deltas of proc_bytes).

    A cgroup can hold many processes (cron.service: all cron jobs), so its first pid is not named.
    IO that no readable process explains stays on a cgroup line with its process count and no pid: also when
    all processes were read, since swap and page-cache writeback are charged to the cgroup, not to a process."""
    def user(cg, r, w, **kw):
        return {"cgroup": cg, "read_mbs": round(r / 1e6, 1), "write_mbs": round(w / 1e6, 1), "device": device, **kw}

    out, done_r, done_w, unmeasured = [], 0.0, 0.0, 0
    for pid, cg in sorted(procs.items()):
        if pid not in pr0 or pid not in pr1:
            unmeasured += 1  # unreadable (another user), or new since the previous sample
            continue
        prd, pwr = max(pr1[pid][0] - pr0[pid][0], 0) / dt, max(pr1[pid][1] - pr0[pid][1], 0) / dt
        if prd + pwr < MIN_RATE:
            continue
        prd, pwr = min(prd, rd), min(pwr, wr)  # a fallback /proc/<pid>/io can jump (reaped children)
        out.append(user(cg, prd, pwr, pid=pid))
        done_r, done_w = done_r + prd, done_w + pwr
    if not out and unmeasured == 1 and len(procs) == 1:
        pid, cg = next(iter(procs.items()))  # the only process: it does the IO
        return [user(cg, rd, wr, pid=pid)]
    left_r, left_w = max(rd - done_r, 0.0), max(wr - done_w, 0.0)
    if not out or left_r + left_w >= MIN_RATE:
        out.append(user(path, left_r, left_w, nprocs=len(procs)))
    return out


def disk_stats() -> dict[str, tuple[int, int, int]]:
    """{device name: (sectors read, sectors written, ms busy)} for whole disks and LVM volumes."""
    out = {}
    try:
        lines = DISKSTATS.read_text().splitlines()
    except OSError:
        return out
    try:
        whole = {p.name for p in SYS_BLOCK.iterdir()}
    except OSError:
        whole = set()
    for line in lines:
        f = line.split()
        if len(f) < 13 or f[2].startswith(_SKIP_DISKS) or (whole and f[2] not in whole):
            continue
        try:
            out[dev_name(f"{f[0]}:{f[1]}")] = (int(f[5]), int(f[9]), int(f[12]))
        except ValueError:
            continue
    return out


class Sampler:
    """Rates between two samples: per IO user (read/write bytes/s, main device) and per disk (busy %)."""

    def __init__(self) -> None:
        # (time, cgroup bytes, aggregates, disk stats, process bytes, members, leaf memory.stat, swap pages)
        self.prev: tuple | None = None
        self.last: tuple | None = None

    def sample(self) -> None:
        """io.stat of the cgroups, /proc/diskstats, and /proc/<pid>/io of the processes in the busiest cgroups.

        A process gets a rate when its cgroup was busy in two samples in a row."""
        now = time.monotonic()
        if self.last is not None and now - self.last[0] < 0.5:
            return
        cg, agg = cgroup_bytes()
        members: dict[str, dict[int, str]] = {}
        if self.last is not None:
            rates = _cg_rates(self.last[1], cg, max(now - self.last[0], 1e-3))
            busy = sorted((p for p, (r, w, _) in rates.items() if r + w >= MIN_RATE),
                          key=lambda p: -(rates[p][0] + rates[p][1]))[:TOP_N * 2]
            members = {p: cgroup_procs(p, p in agg) for p in busy}
        pids = {pid for m in members.values() for pid in m}
        leaves = {p: leaf_stats(p) for p in members if p in agg}
        self.prev, self.last = self.last, (now, cg, agg, disk_stats(), proc_bytes(pids), members, leaves, swap_pages())

    def rates(self) -> tuple[list[dict], list[dict]]:
        """(top IO users, busy disks) between the last two samples, biggest first.

        An IO user is a process (with pid) or, when no readable process explains the IO, a cgroup
        (with nprocs and no pid)."""
        if not self.prev or not self.last:
            return [], []
        (t0, cg0, _, dk0, pr0, _, lv0, _), (t1, cg1, agg, dk1, pr1, members, lv1, _) = self.prev, self.last
        dt = max(t1 - t0, 1e-3)
        users = []
        for path, (rd, wr, per) in _cg_rates(cg0, cg1, dt).items():
            if rd + wr < MIN_RATE:
                continue
            main = dev_name(max(per, key=lambda d: sum(per[d])))
            got = _attribute(path, rd, wr, main, members.get(path, {}), pr0, pr1, dt)
            if path in agg and path in lv0 and path in lv1:
                for u in got:
                    if not u.get("pid") and u["cgroup"] == path:  # the IO no process explains: split it per leaf
                        u["leaves"] = leaf_rates(lv0[path], lv1[path], members.get(path, {}), pr0, pr1, dt)
            users += got
        users = [u for u in users if u["read_mbs"] + u["write_mbs"] > 0]
        users.sort(key=lambda u: -(u["read_mbs"] + u["write_mbs"]))
        disks = []
        for name, (rs, ws, busy) in dk1.items():
            if name not in dk0:
                continue
            r0, w0, b0 = dk0[name]
            pct = min(100.0, 100 * (busy - b0) / (dt * 1000))
            if pct < 1:
                continue
            disks.append({"device": name, "busy_pct": round(pct), "read_mbs": round((rs - r0) * 512 / dt / 1e6, 1),
                          "write_mbs": round((ws - w0) * 512 / dt / 1e6, 1)})
        disks.sort(key=lambda d: -d["busy_pct"])
        return users[:TOP_N], disks[:3]

    def kernel(self) -> dict:
        """The kernel writeback state now: Dirty and Writeback MB (/proc/meminfo), and swap in/out MB/s
        between the last two samples (/proc/vmstat), or {} without data."""
        out: dict = {}
        try:
            mi = dict(line.split(":", 1) for line in MEMINFO.read_text().splitlines() if ":" in line)
            out["dirty_mb"] = round(int(mi["Dirty"].split()[0]) * 1024 / 1e6)
            out["writeback_mb"] = round(int(mi["Writeback"].split()[0]) * 1024 / 1e6)
        except (OSError, KeyError, ValueError, IndexError):
            pass
        if self.prev and self.last and self.prev[7] and self.last[7]:
            dt = max(self.last[0] - self.prev[0], 1e-3)
            (i0, o0), (i1, o1) = self.prev[7], self.last[7]
            out["swap_in_mbs"] = round(max(i1 - i0, 0) * PAGE / dt / 1e6, 1)
            out["swap_out_mbs"] = round(max(o1 - o0, 0) * PAGE / dt / 1e6, 1)
        return out

    def report(self, ctx=None) -> dict:
        """{"top_io": [...], "disks": [...], "kernel": {...}}; each IO user has its owner and one of its
        commands; an aggregate cgroup line has its top leaves ("leaves"), each with its owner."""
        users, disks = self.rates()
        if users and ctx is None:
            from . import owners
            ctx = owners.Context()
        for u in users:
            u["owner"], u["pid"], u["cmd"] = describe(u["cgroup"], ctx, u.get("pid"))
            for leaf in u.get("leaves", []):
                leaf["owner"] = describe(leaf["cgroup"], ctx, leaf.get("pid"))[0]
        return {"top_io": users, "disks": disks, "kernel": self.kernel()}


def describe(cgroup: str, ctx=None, pid: int | None = None) -> tuple[str, int | None, str]:
    """(owner, pid, its command) of a process, or (owner of the cgroup, None, "") without a pid.

    No pid is guessed: a cgroup's first process need not be the one that does the IO."""
    from . import owners
    cmd = ""
    if pid:
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()[:150]
        except OSError:
            pass
    try:
        ctx = ctx or owners.Context()
        who = owners.owner(pid, ctx, cgroup) if pid else owners.owner(0, ctx, cgroup)
    except Exception:
        who = "?"
    return who, pid, cmd


def fmt_users(top_io: list[dict], n: int = 5, cmd_len: int = 100) -> list[str]:
    """One line per IO user: 'read 245.0 MB/s, write 0.0 MB/s on hdd12t-data [owner: ...] pid N: cmd'.

    Without a pid: '... [owner: cron] cgroup /system.slice/cron.service, 13 processes'."""
    out = []
    for u in top_io[:n]:
        if u.get("pid"):
            pid = f" pid {u['pid']}"
        else:  # the cgroup: no process explains its IO
            k = u.get("nprocs")
            pid = f" cgroup {u.get('cgroup', '?')}" + (f", {k} process{'es' if k != 1 else ''}" if k else "")
        cmd = f": {u['cmd'][:cmd_len]}" if u.get("cmd") else ""
        out.append(f"read {u['read_mbs']:.1f} MB/s, write {u['write_mbs']:.1f} MB/s on {u.get('device', '?')} "
                   f"[owner: {u.get('owner', '?')}]{pid}{cmd}{fmt_leaves(u)}")
    return out


def _leaf_name(cg: str) -> str:
    """The last part of a cgroup path, with systemd's escapes undone (app-pf\\x2djob.slice -> app-pf-job.slice)."""
    return cg.rsplit("/", 1)[-1].replace("\\x2d", "-")


def fmt_leaves(u: dict) -> str:
    """'; top leaves: unit x: swap out 38.0 MB/s, 120 MB dirty; ...' for an aggregate cgroup line, else ''.

    'leaves' is in the dict only for an aggregate cgroup: an empty list says that no leaf explains the IO."""
    if "leaves" not in u:
        return ""
    parts = []
    for leaf in u["leaves"]:
        who = leaf.get("owner") or "?"
        name = _leaf_name(leaf["cgroup"])
        if who == "?":
            who = name
        elif who == "a terminal or SSH session":
            who = f"{who} ({name})"  # the leaf name tells which session
        nums = [f"{k} {leaf[f]:.1f} MB/s" for k, f in (("swap out", "swap_out_mbs"), ("swap in", "swap_in_mbs"),
                                                       ("write", "write_mbs"), ("read", "read_mbs")) if leaf.get(f)]
        if leaf.get("pending_mb"):
            nums.append(f"{leaf['pending_mb']} MB dirty")
        parts.append(f"{who}: {', '.join(nums) or 'little'}" + (f" (pid {leaf['pid']})" if leaf.get("pid") else ""))
    lead = "; top leaves (file writeback not split): "
    return lead + "; ".join(parts) if parts else "; no leaf cgroup explains it (file writeback or ended processes)"


def fmt_kernel(kernel: dict, disks: list[dict] | None = None) -> str:
    """'Kernel: swap out 50.2 MB/s, swap in 9.0 MB/s, Dirty 62 MB, Writeback 0 MB.', with a note when swap
    is the main part of the disk IO (half of the busiest disk's writes or reads, or more). '' without data."""
    if not kernel:
        return ""
    parts = [f"{k} {kernel[f]:.1f} MB/s" for k, f in (("swap out", "swap_out_mbs"), ("swap in", "swap_in_mbs"))
             if f in kernel]
    parts += [f"{k} {kernel[f]} MB" for k, f in (("Dirty", "dirty_mb"), ("Writeback", "writeback_mb")) if f in kernel]
    note = ""
    if disks:
        dw = max(d.get("write_mbs", 0) for d in disks)
        dr = max(d.get("read_mbs", 0) for d in disks)
        so, si = kernel.get("swap_out_mbs", 0), kernel.get("swap_in_mbs", 0)
        if (dw >= 1 and so >= dw / 2) or (dr >= 1 and si >= dr / 2):
            note = " Swap is the main part of the disk IO."
    return f"Kernel: {', '.join(parts)}.{note}"


def fmt_disks(disks: list[dict]) -> str:
    """'hdd12t-data 97% busy (read 245.0 MB/s, write 1.2 MB/s)' joined by '; '."""
    return "; ".join(f"{d['device']} {d['busy_pct']}% busy (read {d['read_mbs']:.1f} MB/s, write {d['write_mbs']:.1f} MB/s)"
                     for d in disks)


def _block(name: str) -> str | None:
    """The /sys/block entry of a device name: sda, dm-1 for 'hdd12t-data', sda for the partition sda3."""
    try:
        entries = sorted(SYS_BLOCK.iterdir())
    except OSError:
        return None
    if (SYS_BLOCK / name).is_dir():
        return name
    for b in entries:
        try:
            if b.name.startswith("dm-") and (b / "dm" / "name").read_text().strip() == name:
                return b.name
        except OSError:
            pass
        if (b / name).is_dir():  # a partition of the disk b
            return b.name
    return None


def phys_disks(name: str, _depth: int = 0) -> list[str]:
    """The physical disks under a device: an LVM volume gives the disks of its slaves (partitions -> disk)."""
    b = _block(name)
    if b is None or _depth > 4:
        return []
    try:
        slaves = sorted(p.name for p in (SYS_BLOCK / b / "slaves").iterdir())
    except OSError:
        slaves = []
    if not slaves:
        return [b]
    out: list[str] = []
    for s in slaves:
        for d in phys_disks(s, _depth + 1):
            if d not in out:
                out.append(d)
    return out


def scheduler(disk: str) -> str | None:
    """The active IO scheduler of a disk ('none', 'mq-deadline', 'bfq'), from /sys/block/<disk>/queue/scheduler."""
    try:
        text = (SYS_BLOCK / disk / "queue" / "scheduler").read_text()
    except OSError:
        return None
    for w in text.split():
        if w.startswith("[") and w.endswith("]"):
            return w[1:-1]
    return text.strip() or None


def user_io_delegated(uid: int | None = None) -> bool:
    """True if the io controller is delegated to user@UID.service: only then do IO limits on user units work."""
    uid = os.getuid() if uid is None else uid
    try:
        ctl = (CG_ROOT / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service" / "cgroup.controllers").read_text()
    except OSError:
        return False
    return "io" in ctl.split()


def io_advice(devices) -> str:
    """How to limit the IO of a job on these devices; the advice depends on the IO scheduler of each disk.

    Only bfq honours the IO classes (ionice) and IO weights (IOWeight, --blkio-weight). With none or
    mq-deadline only absolute limits, fewer jobs and smaller batches work."""
    disks: list[str] = []
    for name in devices:
        for d in phys_disks(name):
            if d not in disks:
                disks.append(d)
    sched = {d: scheduler(d) for d in disks}
    bfq = [d for d in disks if sched[d] == "bfq"]
    other = [d for d in disks if sched[d] != "bfq"]
    parts = ["Ask for one large read or copy at a time, run under `heavy` (one slot), fewer parallel readers, "
             "or smaller batches."]
    if other or not disks:
        dev = f"/dev/{other[0]}" if other else "/dev/<disk>"
        named = ", ".join(f"{d} [{sched[d] or '?'}]" for d in other)
        parts.append((f"IO scheduler {named}: " if named else "")
                     + "ionice, IOWeight and --blkio-weight have no effect there; do not ask for them. "
                     f"A fixed limit works: in a container, at `docker run` only (`docker update` can not change it), "
                     f"`--device-read-bps {dev}:30mb --device-write-bps {dev}:30mb --memory 1g`. "
                     "The write limit holds only with a small `--memory` limit (for example 1g for a copy job). "
                     "Without it, writes go to the page cache, and the kernel flushes them at full speed.")
        if user_io_delegated():
            parts.append(f"For a user unit: `systemd-run --user -p IOReadBandwidthMax=\"{dev} 30M\" -p "
                         f"IOWriteBandwidthMax=\"{dev} 30M\" <command>`, or `systemctl --user set-property <unit> "
                         f"IOReadBandwidthMax=\"{dev} 30M\"`.")
        else:
            parts.append("IO limits on user units (IOReadBandwidthMax) have no effect here: the io controller "
                         "is not delegated to user@UID.service.")
    if bfq:
        parts.append(f"On {', '.join(bfq)} [bfq] the idle IO class works: `ionice -c3 <command>` "
                     "(in a container: `docker exec <c> ionice -c3 <command>`).")
    return " ".join(parts)


def stall_devices(state: dict) -> list[str]:
    """The devices of a disk stall: the busy disks and the devices of the top IO users."""
    out: list[str] = []
    for name in [d.get("device") for d in state.get("disks", [])] + [u.get("device") for u in state.get("top_io", [])]:
        if name and name != "?" and name not in out:
            out.append(name)
    return out
