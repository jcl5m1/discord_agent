"""Large agent scripts outside heavy (#2834): find them, signal them safely, tell the agent that owns them.

An agent must run anything over 2 GB through `heavy`. A script that it starts directly is not in heavy's plan, so it
can bring the RAM to critical while legal heavy jobs run (12-31 01:52: a 5.4 GB script; the monitor stopped a heavy
job). health.Actor stops such a script before a heavy job, and warns its agent when the level is warn or worse.

A candidate is a process tree (its root and all its children) that passes every rule here. A tree that fails one
rule, or whose class is not clear, is never a candidate; then the victim order of health.py applies.
- It is in one agent session's scope (agent-<instance>-<id>.scope), with all its processes, and all are of our user.
  So a heavy job, a container, a service, a terminal, the desktop and the user's browser are never candidates.
- Its root was started by a tool shell of the agent CLI (the Bash tool of claude), or it is detached (its parent is
  the user's systemd). Another direct child of a CLI can be an MCP server: it is not a candidate.
- The root is not a shell: a shell only holds the command.
- No process of the tree is an agent CLI, a name of health.PROTECTED_NAMES or NEVER, a harness program (also the
  `heavy` client), an MCP server, or a process that holds a heavy slot; and the tree is not in the cgroup of a hold.
- Its size (RSS + swap; for a tree the proportional size, so shared pages count once) is at or over the limit.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
from dataclasses import dataclass, field
from pathlib import Path

from . import config, health, owners

log = logging.getLogger("rogue")

PROC = Path("/proc")
CLIS = owners._AGENT_CLIS | {"codex"}
SHELLS = {"bash", "sh", "dash", "zsh", "fish"}
# Next to health.PROTECTED_NAMES: browsers, terminals, databases, and the clients that pass a signal to a container.
NEVER = {
    "chrome", "chromium", "chromium-browse", "chromium-browser", "chrome-headless", "headless_shell", "firefox",
    "firefox-bin", "brave", "msedge", "electron", "code", "tmux", "tmux: server", "tmux: client", "screen", "ttyd",
    "mosh-server", "Xvfb", "Xvnc", "npm", "npx", "MainThread", "mysqld", "mariadbd", "redis-server", "mongod", "minio",
    "etcd", "clickhouse", "clickhouse-serv", "clickhouse-server", "docker", "docker-compose", "podman", "conmon", "runc", "heavy", "wl", "systemd-run", "sudo",
}
_HARNESS = re.compile(r"-m harness\.|\bharness/\w+\.py\b|/bin/(heavy|wl)\b")
_MCP = re.compile(r"mcp", re.I)
_TOOL_SHELL = "/shell-snapshots/"  # in the command of each shell that claude's Bash tool starts
_SECRET = re.compile(r"(?i)((?:token|secret|passw(?:or)?d|api[-_]?key)\w*[= ]+)\S+")


@dataclass
class Proc:
    pid: int
    ppid: int
    uid: int
    comm: str
    start: int  # start time in clock ticks since boot: with the pid, the identity of the process
    cg: str
    mib: int  # RSS + swap
    cmd: str = ""


@dataclass
class Script:
    root: Proc
    tree: list[Proc]  # the root first
    size_mib: int
    label: str  # the instance name in the scope name
    skip: str | None = None  # why it is not a candidate
    key: tuple[int, int] = field(init=False)

    def __post_init__(self):
        self.key = (self.root.pid, self.root.start)


def read_proc(pid: int) -> Proc | None:
    """One process without its command line, or None (it ended, or it is a zombie)."""
    d = PROC / str(pid)
    try:
        stat = (d / "stat").read_text()
        f = stat[stat.rindex(")") + 2:].split()
        if f[0] in "ZX":
            return None
        st = {k: v.split() for k, _, v in (x.partition(":") for x in (d / "status").read_text().splitlines())}
        cg = next((x[3:] for x in (d / "cgroup").read_text().splitlines() if x.startswith("0::")), "")
        return Proc(pid, int(f[1]), int(st["Uid"][0]), stat[stat.index("(") + 1:stat.rindex(")")], int(f[19]), cg,
                    (int(st.get("VmRSS", ["0"])[0]) + int(st.get("VmSwap", ["0"])[0])) // 1024)
    except (OSError, ValueError, IndexError, KeyError):
        return None


def snapshot() -> dict[int, Proc]:
    return {p.pid: p for p in (read_proc(int(d.name)) for d in PROC.iterdir() if d.name.isdigit()) if p}


def read_cmd(pid: int) -> str:
    try:
        return (PROC / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        return ""


def read_pss(pid: int) -> int | None:
    """Proportional RSS + swap in MiB: pages that the processes of a tree share count once in the sum."""
    try:
        kb = [int(x.split()[1]) for x in (PROC / str(pid) / "smaps_rollup").read_text().splitlines()
              if x.startswith(("Pss:", "SwapPss:"))]
        return sum(kb) // 1024 if kb else None
    except (OSError, ValueError, IndexError):
        return None


def _names(p: Proc) -> set[str]:
    return {p.comm} | {os.path.basename(a) for a in p.cmd.split()[:1]}


def is_cli(p: Proc) -> bool:
    return p.comm in CLIS or any(os.path.basename(a) in CLIS for a in p.cmd.split()[:2])


def is_shell(p: Proc) -> bool:
    return p.comm in SHELLS


def never(p: Proc, extra: set[int] = frozenset()) -> str | None:
    """Why this process must not be stopped, or None."""
    if p.pid in extra or p.pid in (1, os.getpid()):
        return "a harness process or a holder of a heavy slot"
    if not p.cmd:
        return "its command line is not readable"
    if is_cli(p):
        return "an agent CLI"
    hit = _names(p) & (health.PROTECTED_NAMES | NEVER)
    if hit or p.comm.startswith("node"):
        return f"a protected program ({min(hit) if hit else p.comm})"
    if _HARNESS.search(p.cmd) or health.PROTECTED_CMD.search(p.cmd):
        return "a harness program or a heavy client"
    if _TOOL_SHELL not in p.cmd and _MCP.search(p.cmd):
        return "maybe an MCP server"
    return None


def find(limit_mib: float, view: dict, extra: set[int] = frozenset(), procs: dict[int, Proc] | None = None,
         cmd=None, pss=None) -> list[Script]:
    """The process trees of agents at or over the limit, biggest first; skip says why one is not a candidate.
    view: health.heavy_view (its "pids" hold heavy slots)."""
    cmd, pss = cmd or read_cmd, pss or read_pss
    procs = snapshot() if procs is None else procs
    extra = set(extra) | set(view["pids"])
    hold_cgs = [h["cgroup"].strip("/") for h in view["holds"] if h.get("cgroup")]
    kids: dict[int, list[Proc]] = {}
    scopes: dict[str, list[Proc]] = {}
    for p in procs.values():
        kids.setdefault(p.ppid, []).append(p)
        if owners._AGENT_SCOPE.search(p.cg):
            scopes.setdefault(p.cg, []).append(p)
    out = []

    def roots(p: Proc) -> list[Proc]:
        """The first processes at or below p that are not shells. A CLI starts its own search."""
        if is_cli(p):
            return []
        return [r for k in kids.get(p.pid, []) for r in roots(k)] if is_shell(p) else [p]

    def tree(p: Proc) -> list[Proc]:
        return [p] + [q for k in kids.get(p.pid, []) for q in tree(k)]

    for cg, members in scopes.items():
        if sum(p.mib for p in members) < limit_mib:
            continue  # cheap: no command line is read for a small session
        for p in members:
            p.cmd = cmd(p.pid)
        found: list[tuple[Proc, str | None]] = []
        for p in members:
            parent = procs.get(p.ppid)
            if is_cli(p):
                continue
            if parent is not None and parent.cg == cg:
                if is_cli(parent):
                    ok = is_shell(p) and _TOOL_SHELL in p.cmd
                    found += [(r, None if ok else "a direct child of the agent CLI, maybe an MCP server") for r in roots(p)]
                continue
            detached = parent is not None and parent.comm == "systemd"
            found += [(r, None if detached else "its parent is not clear") for r in roots(p)]
        for root, skip in found:
            t = tree(root)
            for p in t:
                p.cmd = p.cmd or cmd(p.pid)
            biggest = max(p.mib for p in t)
            size = biggest
            if len(t) > 1 and sum(p.mib for p in t) >= limit_mib:
                size = max(biggest, sum(pss(p.pid) or 0 for p in t))
            if size < limit_mib:
                continue
            for p in t:
                skip = skip or never(p, extra)
                if p.uid != os.getuid():
                    skip = skip or "a process of another user"
                if p.cg != cg:
                    skip = skip or "a part of it runs in another unit"
            if any(cg.strip("/") == h or cg.strip("/").startswith(h + "/") for h in hold_cgs):
                skip = skip or "in the cgroup of a heavy hold"
            out.append(Script(root, t, size, owners._AGENT_SCOPE.search(cg).group(1), skip))
    return sorted(out, key=lambda s: -s.size_mib)


def same(p: Proc) -> bool:
    """True if the pid is still this process: same start time, user and cgroup, and it did not become a CLI."""
    q = read_proc(p.pid)
    return (q is not None and (q.start, q.uid, q.cg) == (p.start, p.uid, p.cg)
            and q.comm not in CLIS | NEVER | health.PROTECTED_NAMES)


def send(p: Proc, sig: int) -> str:
    """Signal exactly this process: "ok", "gone", or the error. The pidfd keeps the pid from a new process between
    the check and the signal. Never a unit, a scope or a process group."""
    try:
        fd = os.pidfd_open(p.pid)
    except ProcessLookupError:
        return "gone"
    except OSError as e:
        return str(e)
    try:
        if not same(p):
            return "gone"
        signal.pidfd_send_signal(fd, sig)
        return "ok"
    except ProcessLookupError:
        return "gone"
    except OSError as e:
        return str(e)
    finally:
        os.close(fd)


# ------------------------------------------------------------- the message to the agent
def worker(label: str, machine: str) -> str:
    """The worklog name of the instance in a scope name ("harness_2" -> "harness-2@<machine>")."""
    from . import selfheal
    from .providers import base
    name = label.replace("_", "-")
    try:
        for inst in json.loads((config.DATA_DIR / "instances.json").read_text()).values():
            if base._UNIT_CHARS.sub("_", inst.get("name") or "").strip("._-")[:60] == label:
                name = inst["name"]
                break
    except (OSError, ValueError, AttributeError):
        pass
    return f"{selfheal.slug(name)}@{machine}"


def shown(cmd: str, n: int = 300) -> str:
    return _SECRET.sub(r"\1***", " ".join(cmd.split()))[:n]


def message(s: Script, stopped: bool, machine: str) -> str:
    gb = s.size_mib / 1024
    what = f"pid {s.root.pid} ({gb:.1f} GB RAM + swap" + (f", {len(s.tree)} processes" if len(s.tree) > 1 else "") + ")"
    limit = f"{config.HEALTH_SCRIPT_GIB:g} GB"
    again = (f"`heavy --class ml-cpu --mem {int(gb * 1.25) + 1}G --resumable -- <command>` (class gpu for a GPU job; "
             "leave out --resumable if the script cannot continue its earlier work)")
    if stopped:
        head = f"Health monitor: the RAM of {machine} was critical, so the monitor stopped your script {what}, not a heavy job."
        tail = f"It ran outside `heavy` and was over {limit}. Start it again through heavy: {again}."
    else:
        head = f"Health monitor: the RAM of {machine} is low, and your script {what} runs outside `heavy`."
        tail = (f"A script over {limit} must run through heavy. Please stop it and start it again: {again}. "
                "If the RAM becomes critical, the monitor stops this script first.")
    return f"{head}\nCommand: {shown(s.root.cmd)}\n{tail}"


def tell(s: Script, stopped: bool) -> bool:
    """One worklog message to the agent that owns the script (no Discord post). True if it was sent."""
    from . import agentmail_bridge, selfheal
    machine = selfheal.host()
    to = worker(s.label, machine)
    try:
        ok, res = agentmail_bridge.send_worklog(to, message(s, stopped, machine), as_=f"harness@{machine}")
    except Exception as e:  # noqa: BLE001  the bot may be down
        ok, res = False, str(e)
    log.info("rogue: message to %s about pid %d (%s): %s", to, s.root.pid, "stopped" if stopped else "warning",
             "ok" if ok else f"FAILED {res[:200]}")
    return ok
