"""The measured disk use of one heavy job (work item 2724), for the pressure governor (harness/heavy_gov.py).

The io controller is not delegated to the user slice, so a heavy scope has no io.stat (no IOs per disk). Three cheap
readings replace it, and none of them reads a disk:
- MB/s: /proc/<pid>/io of the scope's processes (heavy_io.scope_bytes).
- Stall: the scope's own io.pressure ("some" total): the % of the time that a task of the job waited for a disk. Random
  reads on the HDD give few MB/s and a high stall; a GPU job that only computes gives 0.
- On which disks: the open files (/proc/<pid>/fdinfo mnt_id -> mountinfo) and the big or shared file maps
  (/proc/<pid>/maps) of the last SEEN_S. Read only while the job does IO. None: not known.
Labelled containers run in system.slice and have io.stat: MB/s and IOs per second for each disk, and their io.pressure.
"""

from __future__ import annotations

import os
import time
from collections import deque
from pathlib import Path

from . import iomon

MB = 1e6
WINDOW_S = 60.0  # the rates are means over up to this long
MIN_S = 10.0  # no rates before this much time is measured
SEEN_S = 120.0  # an open file counts this long
MAX_PIDS = 200
MAP_MIN = 64 << 20  # a private file map counts from this size (libraries are smaller)
_disks: dict[str, tuple[str, ...]] = {}


def _dev_disks(majmin: str) -> tuple[str, ...]:
    """The physical disks of a major:minor (an LVM volume: the disks below it)."""
    if majmin.startswith("0:"):
        return ()  # tmpfs, proc, overlay, network: no block device
    if majmin not in _disks:
        _disks[majmin] = tuple(iomon.phys_disks(iomon.dev_name(majmin)))
    return _disks[majmin]


def stall_us(cg: Path) -> int:
    try:
        return int((cg / "io.pressure").read_text().splitlines()[0].rsplit("total=", 1)[1])
    except (OSError, IndexError, ValueError):
        return 0


def io_stat(cg: Path) -> dict[str, tuple[int, int]]:
    """{physical disk: (bytes, IOs)} of a cgroup with io.stat. LVM volumes are left out: their disks have a line."""
    out = {}
    try:
        lines = (cg / "io.stat").read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        dev, *kv = line.split()
        name = iomon.dev_name(dev)
        if _dev_disks(dev) != (name,):
            continue
        v = dict(x.split("=", 1) for x in kv if "=" in x)
        out[name] = (int(v.get("rbytes", 0)) + int(v.get("wbytes", 0)), int(v.get("rios", 0)) + int(v.get("wios", 0)))
    return out


def _map_devs(text: str) -> set[str]:
    out = set()
    for line in text.splitlines():
        f = line.split(None, 5)
        if len(f) < 6 or f[3] == "00:00" or ".so" in f[5]:
            continue
        a, b = (int(x, 16) for x in f[0].split("-"))
        if f[1].endswith("s") or b - a >= MAP_MIN:
            out.add(":".join(str(int(x, 16)) for x in f[3].split(":")))
    return out


def open_disks(pids, proc: Path | None = None) -> set[str]:
    """The physical disks of the open files and of the big or shared file maps of the processes."""
    proc = proc or iomon.PROC
    mounts: dict[str, dict[str, str]] = {}  # mount namespace -> {mount id: major:minor}
    devs: set[str] = set()
    for pid in list(pids)[:MAX_PIDS]:
        d = proc / str(pid)
        try:
            ns = os.readlink(d / "ns" / "mnt")
            if ns not in mounts:
                mounts[ns] = {f[0]: f[2] for f in (x.split(None, 3) for x in
                                                   (d / "mountinfo").read_text().splitlines()) if len(f) > 2}
            fds = os.listdir(d / "fdinfo")
        except OSError:
            continue
        for fd in fds:
            try:
                text = (d / "fdinfo" / fd).read_text()
            except OSError:
                continue
            mid = next((x.split()[1] for x in text.splitlines() if x.startswith("mnt_id:")), "")
            if mid in mounts[ns]:
                devs.add(mounts[ns][mid])
        try:
            devs |= _map_devs((d / "maps").read_text())
        except (OSError, ValueError):
            pass
    return {x for dev in devs for x in _dev_disks(dev)}


class Use:
    """step() at each poll gives the job's use (None until MIN_S is measured):
    {"mbs", "stall"} of the scope, "on": the disks of its open files (None: not known),
    "ctr": {"stall", "disks": {disk: [MB/s, IOs/s]}} of its containers."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.raw: dict = {}  # the last counters by source
        self.sums: dict = {}  # the sums of the increases (a counter that drops adds nothing)
        self.hist: deque = deque()
        self.seen: dict[str, float] = {}

    def _add(self, key, value: int) -> None:
        if key in self.raw:
            name = ("ctr", *key[2:]) if key[0] == "ctr" else key  # without the container id
            self.sums[name] = self.sums.get(name, 0) + max(0, value - self.raw[key])
        self.raw[key] = value

    def step(self, cg: Path, ctrs=(), min_mbs: float = 1.0, min_stall: float = 5.0) -> dict | None:
        from . import heavy_io
        now = self.clock()
        self._add(("bytes",), heavy_io.scope_bytes(cg))
        self._add(("stall",), stall_us(cg))
        for cid in ctrs:
            c = heavy_io.CG_ROOT / "system.slice" / f"docker-{cid}.scope"
            if not c.is_dir():
                continue
            self._add(("ctr", cid, "stall"), stall_us(c))
            for d, (b, n) in io_stat(c).items():
                self._add(("ctr", cid, "bytes", d), b)
                self._add(("ctr", cid, "ios", d), n)
        self.hist.append((now, dict(self.sums)))
        while len(self.hist) > 2 and now - self.hist[1][0] >= WINDOW_S:
            self.hist.popleft()
        t0, old = self.hist[0]
        dt = now - t0
        if dt < MIN_S:
            return None
        r = {k: (v - old.get(k, 0)) / dt for k, v in self.sums.items()}
        mbs, stall = r.get(("bytes",), 0) / MB, min(100.0, r.get(("stall",), 0) / 1e4)
        if mbs >= min_mbs or stall >= min_stall:
            pids = iomon.cgroup_procs(str(cg)[len(str(heavy_io.CG_ROOT)):], deep=True)
            self.seen.update({d: now for d in open_disks(pids)})
        self.seen = {d: t for d, t in self.seen.items() if now - t <= SEEN_S}
        disks = {k[2]: [round(v / MB, 1), round(r.get(("ctr", "ios", k[2]), 0), 1)]
                 for k, v in r.items() if k[:2] == ("ctr", "bytes")}
        return {"mbs": round(mbs, 1), "stall": round(stall, 1), "on": sorted(self.seen) or None,
                "ctr": {"stall": round(min(100.0, r.get(("ctr", "stall"), 0) / 1e4), 1), "disks": disks}}


def causes(use: dict, devs: set[str] | None, iops: dict[str, float], p: dict) -> str | None:
    """Why the job causes the load of the disks devs in a real share (None: it does not). devs None: IO pressure that
    no disk explains, so every disk counts. iops: the IOs per second of each disk now."""
    ctr = use.get("ctr") or {}
    cd = {d: v for d, v in (ctr.get("disks") or {}).items() if devs is None or d in devs}
    scope = devs is None or use.get("on") is None or bool(devs & set(use["on"]))
    mbs = (use.get("mbs") or 0.0 if scope else 0.0) + sum(v[0] for v in cd.values())
    where = f"on disk {', '.join(sorted(devs))}" if devs else "of disk IO"
    if mbs >= p["io_mbs"]:
        return f"it does {mbs:g} MB/s {where}"
    if scope and (use.get("stall") or 0) >= p["io_stall_pct"]:
        return f"it waits for a disk {use['stall']:.0f} % of the time ({where})"
    if sum(v[1] for v in cd.values()) >= 1 and (ctr.get("stall") or 0) >= p["io_stall_pct"]:
        return f"its containers wait for a disk {ctr['stall']:.0f} % of the time ({where})"
    for d, (_mb, n) in sorted(cd.items()):
        if iops.get(d) and n >= 10 and 100 * n / iops[d] >= p["io_share_pct"]:
            return f"its containers do {n:.0f} of the {iops[d]:.0f} IOs/s on disk {d}"
    return None
